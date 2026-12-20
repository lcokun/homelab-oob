#!/usr/bin/env python3
"""Recover the room's uplink when the router's Wi-Fi link to the ZTE gateway drops.

Runs on the Wyse, which is wired into the room router, a Xiaomi AX3000T on OpenWrt,
whose Wi-Fi client link to the ZTE carries all of the room's traffic. When the ZTE
stops answering, the watchdog restarts the router's uplink radio, and reboots the
router if that didn't help. If the Wyse itself has no default route, the fault is
on its own side and the router is left alone.
While the link is up it also sends a heartbeat to healthchecks.io (which alerts
when the room goes quiet) and logs ping loss/RTT and the uplink signal.

Usage:
  room-watchdog.py                 watch loop (started by room-watchdog.service)
  room-watchdog.py --test          log in and read the uplink, no changes
  room-watchdog.py --restart-wifi  restart the router's uplink radio now
  room-watchdog.py --reboot-now    reboot the router now
"""
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import NamedTuple

ROUTER_UBUS_URL = "http://192.168.69.1/ubus"
GATEWAY_IP = "192.168.0.1"  # the ZTE, reached through the router's uplink
NULL_SESSION = "0" * 32
# Sessions expire on their own, so the router login needs no logout permission.
SESSION_TIMEOUT_S = 60
UPLINK_DEVICE = "phy1-sta0"  # the router's Wi-Fi client interface to the ZTE
UPLINK_RADIO = "radio1"
WIFI_COMMAND = "/sbin/wifi"
WIFI_RESTART_PAUSE_S = 5
CHECK_INTERVAL_S = 60
FAILURES_BEFORE_RECOVERY = 5
RECOVERY_COOLDOWN_S = 10 * 60  # a router reboot takes ~3.5 min to bring the uplink back
HEARTBEAT_EVERY_CHECKS = 5
UPLINK_EVERY_CHECKS = 10
HTTP_TIMEOUT_S = 10
STATE_DIR = Path("/var/lib/homelab-oob")
LOG_PATH = STATE_DIR / "room-watchdog.log"  # ws-remote.py sends its last lines to the dashboard
SIGNAL_LOG_PATH = STATE_DIR / "uplink-signal.csv"  # epoch,signal_dbm
LINK_LOG_PATH = STATE_DIR / "uplink-loss.csv"  # epoch,loss_pct,avg_ms per check
ROUTE_TABLE_PATH = Path("/proc/net/route")
DEFAULT_DESTINATION = "00000000"  # 0.0.0.0 in /proc/net/route's hex notation
NETWORK_ERRORS = (OSError, http.client.HTTPException)  # URLError and timeouts are OSErrors
CURL = ["curl", "-sS", "-m", "20", "--retry", "2"]
NTFY_URL = "https://ntfy.sh"
KBIT_PER_MBIT = 1000
# iputils ping summary: "3 packets transmitted, 2 received, 33.3333% packet loss, time 2003ms"
# and "rtt min/avg/max/mdev = 1.149/1.241/1.303/0.063 ms" (absent when nothing came back)
LOSS_PATTERN = re.compile(r"([\d.]+)% packet loss")
AVG_RTT_PATTERN = re.compile(r"min/avg/max/mdev = [\d.]+/([\d.]+)/")
TOTAL_LOSS = 100.0


class Config(NamedTuple):
    username: str
    password: str
    heartbeat_url: str | None
    alert_topic: str | None


class PingResult(NamedTuple):
    loss_pct: float
    avg_ms: str  # empty with no reply


class RouterError(Exception):
    pass


class CurlError(Exception):
    pass


def log(message):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())} {message}"
    print(line, flush=True)
    try:
        with LOG_PATH.open("a") as log_file:
            log_file.write(line + "\n")
    except OSError as error:
        print(f"cannot write {LOG_PATH}: {error}", file=sys.stderr, flush=True)


def parse_ping(output):
    loss = LOSS_PATTERN.search(output)
    avg_rtt = AVG_RTT_PATTERN.search(output)
    # no summary at all (e.g. "Network is unreachable") counts as total loss
    return PingResult(float(loss.group(1)) if loss else TOTAL_LOSS, avg_rtt.group(1) if avg_rtt else "")


def ping_gateway():
    ping = subprocess.run(["ping", "-c", "3", "-W", "2", "-q", GATEWAY_IP],
                          capture_output=True, text=True, check=False)
    return parse_ping(ping.stdout)


def has_default_route(route_table):
    entries = route_table.splitlines()[1:]  # the first line is the column header
    return any(entry.split()[1] == DEFAULT_DESTINATION for entry in entries)


def record_link(result):
    with LINK_LOG_PATH.open("a") as link_log:
        link_log.write(f"{int(time.time())},{result.loss_pct:.0f},{result.avg_ms}\n")


def curl(args, data=None):
    process = subprocess.run(CURL + args, input=data, capture_output=True, text=True, check=False)
    if process.returncode != 0:
        raise CurlError(f"curl exit {process.returncode}: {process.stderr.strip()}")
    return process.stdout


def send_heartbeat(url):
    curl(["-f", "-o", "/dev/null", url])


def publish_alert(topic, title, message, priority):
    curl(["-f", "-o", "/dev/null", "-H", f"Title: {title}", "-H", f"Priority: {priority}",
          "--data-binary", "@-", f"{NTFY_URL}/{topic}"], message)


def ubus_call(session, obj, method, args):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "call",
                       "params": [session, obj, method, args]})
    request = urllib.request.Request(ROUTER_UBUS_URL, body.encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:
        reply = json.load(response)
    result = reply.get("result")
    if not result or result[0] != 0:
        raise RouterError(f"{obj}.{method} failed: {reply}")
    return result[1] if len(result) > 1 else {}


def login(username, password):
    reply = ubus_call(NULL_SESSION, "session", "login",
                      {"username": username, "password": password, "timeout": SESSION_TIMEOUT_S})
    session = reply.get("ubus_rpc_session")
    if not session:
        raise RouterError("login returned no session")
    return session


def run_wifi(session, action):
    # network.wireless would be the direct call, but it rejects the ubus_rpc_session
    # argument the web API adds to every call, so this runs /sbin/wifi like LuCI does.
    result = ubus_call(session, "file", "exec", {"command": WIFI_COMMAND, "params": [action, UPLINK_RADIO]})
    if result.get("code") != 0:
        raise RouterError(f"wifi {action} {UPLINK_RADIO} exited {result.get('code')}: "
                          f"{result.get('stderr', '').strip()}")


def restart_uplink_radio(username, password):
    session = login(username, password)
    run_wifi(session, "down")
    time.sleep(WIFI_RESTART_PAUSE_S)
    run_wifi(session, "up")
    log("Wi-Fi restart sent")


def reboot_router(username, password):
    session = login(username, password)
    try:
        ubus_call(session, "system", "reboot", {})
    except NETWORK_ERRORS as error:  # the router can drop the connection as it goes down
        log(f"reboot sent, router stopped answering ({error})")
        return
    log("reboot accepted")


def read_uplink(username, password):
    return ubus_call(login(username, password), "iwinfo", "info", {"device": UPLINK_DEVICE})


def describe_uplink(uplink):
    if "signal" not in uplink:
        return "uplink: not associated"
    return (f"uplink: {uplink.get('ssid')} ch{uplink.get('channel')}, signal {uplink['signal']} dBm, "
            f"{uplink.get('bitrate', 0) / KBIT_PER_MBIT:.0f} Mbit/s")


def record_signal(signal_dbm):
    with SIGNAL_LOG_PATH.open("a") as signal_log:
        signal_log.write(f"{int(time.time())},{signal_dbm}\n")


def check_uplink(config):
    uplink = read_uplink(config.username, config.password)
    log(describe_uplink(uplink))
    if "signal" in uplink:
        record_signal(uplink["signal"])


def format_duration(minutes):
    if minutes >= 90:
        return f"{minutes / 60:.1f} h"
    return f"{minutes:.0f} min"


def notify_recovery(config, minutes, actions_sent, failed_actions):
    if actions_sent:
        cause = f"after the watchdog's {' and '.join(actions_sent)}"
    else:
        cause = f"without watchdog action (on its own, or by hand); {failed_actions} recovery attempts failed"
    publish_alert(config.alert_topic, "Room network back",
                  f"Uplink was down for {format_duration(minutes)}. Recovered {cause}.", "default")


def is_due(checks, every):
    return (checks - 1) % every == 0  # the first check counts, so a restart reports straight away


def run_periodic_checks(config, checks):
    if config.heartbeat_url and is_due(checks, HEARTBEAT_EVERY_CHECKS):
        try:
            send_heartbeat(config.heartbeat_url)
        except CurlError as error:
            log(f"heartbeat failed: {error}")
    if is_due(checks, UPLINK_EVERY_CHECKS):
        try:
            check_uplink(config)
        except NETWORK_ERRORS + (RouterError, ValueError) as error:
            log(f"uplink check failed: {error}")


def attempt_recovery(config, failures, attempts):
    """Restart the uplink radio on the first attempt of an outage, reboot the router after that.

    Returns the name of the action sent; raises if the router refused or didn't answer.
    """
    if attempts == 0:
        log(f"down for {failures} checks, restarting the router's Wi-Fi")
        restart_uplink_radio(config.username, config.password)
        return "Wi-Fi restart"
    log(f"down for {failures} checks, rebooting the router")
    reboot_router(config.username, config.password)
    return "reboot"


def watch(config):
    checks = 0
    failures = 0
    down_since = None
    last_attempt = None
    attempts = 0
    actions_sent = []
    route_missing = False
    log(f"watching {GATEWAY_IP} every {CHECK_INTERVAL_S}s, recovery after {FAILURES_BEFORE_RECOVERY} failures")
    if not config.heartbeat_url or not config.alert_topic:
        log("HC_PING_URL or ALERT_TOPIC not set: heartbeat and alerts are partly off")
    while True:
        checks += 1
        result = ping_gateway()
        try:
            record_link(result)
        except OSError as error:
            log(f"cannot write {LINK_LOG_PATH}: {error}")
        if result.loss_pct < TOTAL_LOSS:
            if down_since is not None:
                minutes = (time.monotonic() - down_since) / 60
                log(f"gateway back after {minutes:.1f} min")
                if failures >= FAILURES_BEFORE_RECOVERY and config.alert_topic:
                    try:
                        notify_recovery(config, minutes, actions_sent, attempts - len(actions_sent))
                    except CurlError as error:
                        log(f"recovery notice failed: {error}")
            failures, down_since, attempts, actions_sent, route_missing = 0, None, 0, [], False
            run_periodic_checks(config, checks)
        elif not has_default_route(ROUTE_TABLE_PATH.read_text()):
            # the fault is on the Wyse's side, so it doesn't count against the router
            if not route_missing:
                log("no default route on the Wyse, leaving the router alone")
            route_missing = True
        else:
            route_missing = False
            failures += 1
            if down_since is None:
                down_since = time.monotonic()
                log("gateway unreachable, uplink likely down")
            cooled_down = last_attempt is None or time.monotonic() - last_attempt >= RECOVERY_COOLDOWN_S
            if failures >= FAILURES_BEFORE_RECOVERY and cooled_down:
                last_attempt = time.monotonic()
                try:
                    actions_sent.append(attempt_recovery(config, failures, attempts))
                except NETWORK_ERRORS + (RouterError, ValueError) as error:
                    log(f"recovery failed: {error}")
                attempts += 1
        time.sleep(CHECK_INTERVAL_S)


def main():
    username, password = os.environ.get("ROUTER_USER"), os.environ.get("ROUTER_PASSWORD")
    if not username or not password:
        log("ROUTER_USER or ROUTER_PASSWORD is not set")
        return 1
    config = Config(username, password, os.environ.get("HC_PING_URL"), os.environ.get("ALERT_TOPIC"))
    mode = sys.argv[1] if len(sys.argv) > 1 else None
    if mode == "--test":
        print(describe_uplink(read_uplink(config.username, config.password)))
    elif mode == "--restart-wifi":
        restart_uplink_radio(config.username, config.password)
    elif mode == "--reboot-now":
        reboot_router(config.username, config.password)
    elif mode is None:
        watch(config)
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
