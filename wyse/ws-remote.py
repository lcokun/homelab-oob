#!/usr/bin/env python3
"""Remote power control over ntfy.sh: the workstation via its BMC, the gaming PC via Wake-on-LAN.

Keeps a live connection to a private ntfy topic for commands and answers on a second
topic. Every 30 minutes, and on a `report` command, it also publishes a status snapshot
to a third topic for the laptop dashboard. Outbound HTTPS only.

Workstation: status | on | off (graceful) | forceoff
Gaming PC: pc-status | pc-on
Dashboard: report
Commands arrive signed as "<command> <unix time> <hex HMAC-SHA256 of the first two>",
keyed with CMD_KEY from the config. Unsigned, stale or replayed ones are rejected,
so knowing the topic name isn't enough to switch anything.
Local use: ws-remote.py <command>   or   ws-remote.py snapshot  (print, don't publish)
"""
import hashlib
import hmac
import json
import socket
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

CURL = ["curl", "-sS", "-m", "20"]
# ntfy sends a keepalive every 45 s, so 2 minutes of silence means the connection is dead.
LIVE_CURL = ["curl", "-sSNf", "--connect-timeout", "20", "--speed-limit", "1", "--speed-time", "120"]
CONFIG_DIR = Path("/etc/homelab-oob")
CONFIG_PATH = CONFIG_DIR / "ws-remote.conf"
BMC_NETRC = CONFIG_DIR / "bmc.netrc"
BMC_SYSTEM_URL = "https://192.168.69.33/redfish/v1/Systems/Self"
BMC_THERMAL_URL = "https://192.168.69.33/redfish/v1/Chassis/Self/Thermal"
BMC_OK_CODES = ("200", "202", "204")
RESET_TYPES = {"on": "On", "off": "GracefulShutdown", "forceoff": "ForceOff"}
PC_CONFIG_KEYS = ("PC_MAC", "PC_HOST", "PC_BROADCAST")
APOLLO_PORT = 47989  # open once Moonlight can connect, which is when the PC is useful
APOLLO_TIMEOUT_S = 3
WOL_PORT = 9
WOL_PACKETS = 3  # UDP broadcast, so send a few in case one gets lost
NTFY_URL = "https://ntfy.sh"
NTFY_MAX_MESSAGE_BYTES = 4096  # bigger messages become attachments
STARTUP_LOOKBACK_S = 45  # catches a command sent while the service was restarting
RECONNECT_MIN_WAIT_S = 5
RECONNECT_MAX_WAIT_S = 60
STATUS_INTERVAL_S = 30 * 60  # ntfy.sh allows 250 messages/day per IP, shared with the workstation
WATCHDOG_LOG_PATH = Path("/var/lib/homelab-oob/room-watchdog.log")
WATCHDOG_UNIT = "room-watchdog.service"
RECENT_EVENTS = 8
# Bounds both clock skew and how long a captured command stays usable.
COMMAND_MAX_AGE_S = 120


class CurlError(Exception):
    pass


class CommandRejected(Exception):
    pass


def log(message):
    print(message, flush=True)  # journald adds the timestamp


def parse_config(text):
    config = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator and not line.startswith("#"):
            config[key.strip()] = value.strip()
    return config


def curl(args, data=None):
    process = subprocess.run(CURL + args, input=data, capture_output=True, text=True, check=False)
    if process.returncode != 0:
        raise CurlError(f"curl exit {process.returncode}: {process.stderr.strip()}")
    return process.stdout


def bmc_auth(pubkey_pin):
    # The BMC's certificate is self-signed for "ami.com", so normal verification
    # can't work; -k skips it and the pinned public key takes its place.
    return ["-k", "--pinnedpubkey", f"sha256//{pubkey_pin}", "--netrc-file", str(BMC_NETRC)]


def bmc_get(url, pubkey_pin):
    return json.loads(curl(["-f"] + bmc_auth(pubkey_pin) + [url]))


def bmc_power_state(pubkey_pin):
    return bmc_get(BMC_SYSTEM_URL, pubkey_pin).get("PowerState", "unknown")


def bmc_sensors(pubkey_pin):
    thermal = bmc_get(BMC_THERMAL_URL, pubkey_pin)
    # Only sensors that are wired up report a reading; the rest are "Absent".
    temps = {t["Name"]: t["ReadingCelsius"] for t in thermal.get("Temperatures", [])
             if t.get("ReadingCelsius") is not None}
    fans = {f["Name"]: f["Reading"] for f in thermal.get("Fans", []) if f.get("Reading") is not None}
    return temps, fans


def bmc_reset(reset_type, pubkey_pin):
    body = json.dumps({"ResetType": reset_type})
    return curl(bmc_auth(pubkey_pin) + ["-H", "Content-Type: application/json",
                "-o", "/dev/null", "-w", "%{http_code}", "--data-binary", "@-",
                BMC_SYSTEM_URL + "/Actions/ComputerSystem.Reset"], body)


def magic_packet(mac):
    return b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16


def send_wake_signal(mac, broadcast):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(WOL_PACKETS):
            sock.sendto(magic_packet(mac), (broadcast, WOL_PORT))


def apollo_answers(host):
    try:
        with socket.create_connection((host, APOLLO_PORT), timeout=APOLLO_TIMEOUT_S):
            return True
    except OSError:
        return False


def pc_status(config):
    if apollo_answers(config["PC_HOST"]):
        return "PC is on (Apollo answers)"
    return "PC is not answering (off, still booting, or Apollo isn't running)"


def pc_on(config):
    if apollo_answers(config["PC_HOST"]):
        return "PC is already on"
    try:
        send_wake_signal(config["PC_MAC"], config["PC_BROADCAST"])
    except (OSError, ValueError) as error:
        return f"pc-on failed: {error}"
    return "wake signal sent"


PC_COMMANDS = {"pc-status": pc_status, "pc-on": pc_on}


def run_pc_command(command, config):
    missing = [key for key in PC_CONFIG_KEYS if not config.get(key)]
    if missing:
        return f"PC not configured: {', '.join(missing)} missing"
    return PC_COMMANDS[command](config)


def run_command(command, config):
    if command in PC_COMMANDS:
        return run_pc_command(command, config)
    pubkey_pin = config["BMC_PUBKEY_PIN"]
    if command == "status":
        return f"workstation is {bmc_power_state(pubkey_pin)}"
    reset_type = RESET_TYPES.get(command)
    if reset_type is None:
        return f"unknown command {command!r} (use: status, on, off, forceoff, report, pc-status, pc-on)"
    code = bmc_reset(reset_type, pubkey_pin)
    if code not in BMC_OK_CODES:
        return f"{command} failed: BMC returned HTTP {code}"
    return f"{command} sent ({reset_type})"


def read_uptime_s():
    return int(float(Path("/proc/uptime").read_text().split()[0]))


def read_available_mem_kb():
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, value = line.split(":", 1)
        if name == "MemAvailable":
            return int(value.split()[0])
    raise ValueError("no MemAvailable in /proc/meminfo")


def read_load_1m():
    return float(Path("/proc/loadavg").read_text().split()[0])


def watchdog_running():
    return subprocess.run(["systemctl", "is-active", "--quiet", WATCHDOG_UNIT], check=False).returncode == 0


def recent_watchdog_events():
    try:
        return WATCHDOG_LOG_PATH.read_text().splitlines()[-RECENT_EVENTS:]
    except OSError as error:
        return [f"cannot read watchdog log: {error}"]


def build_snapshot(pubkey_pin):
    snapshot = {
        "src": "wyse",
        "t": int(time.time()),
        "wyse": {
            "uptime_s": read_uptime_s(),
            "mem_available_kb": read_available_mem_kb(),
            "load_1m": read_load_1m(),
            "watchdog_running": watchdog_running(),
        },
        "events": recent_watchdog_events(),
    }
    try:
        snapshot["power"] = bmc_power_state(pubkey_pin)
        snapshot["temps"], snapshot["fans"] = bmc_sensors(pubkey_pin)
    except (CurlError, ValueError, KeyError) as error:
        snapshot["bmc_error"] = str(error)
    return snapshot


def encode_snapshot(snapshot):
    body = json.dumps(snapshot, separators=(",", ":"), sort_keys=True)
    while len(body) > NTFY_MAX_MESSAGE_BYTES and snapshot["events"]:
        snapshot["events"].pop(0)  # oldest first
        body = json.dumps(snapshot, separators=(",", ":"), sort_keys=True)
    return body


def publish(topic, text, headers=()):
    header_args = [arg for header in headers for arg in ("-H", header)]
    curl(["-f", "-o", "/dev/null", *header_args, "--data-binary", "@-", f"{NTFY_URL}/{topic}"], text)


def publish_snapshot(config):
    publish(config["STATUS_TOPIC"], encode_snapshot(build_snapshot(config["BMC_PUBKEY_PIN"])))


def stream_events(topic, since):
    """Yield ntfy events the moment they arrive. Raises CurlError when the connection ends."""
    url = f"{NTFY_URL}/{topic}/json?since={since}"
    with subprocess.Popen(LIVE_CURL + [url], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            for line in process.stdout:
                yield json.loads(line)
        except BaseException:  # also when the caller stops reading; leaving `with` waits for curl to exit
            process.kill()
            raise
        reason = process.stderr.read().strip()
    raise CurlError(f"curl exit {process.returncode}: {reason}")


def command_signature(key, payload):
    return hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()


def verify_command(key, text, last_timestamp, now):
    """Return (command, timestamp) from a signed "<command> <unix time> <hex hmac>"."""
    parts = text.split()
    if not text.isascii() or len(parts) != 3 or not parts[1].isdigit():
        raise CommandRejected("not a signed command")
    command, timestamp, signature = parts
    if not hmac.compare_digest(command_signature(key, f"{command} {timestamp}"), signature):
        raise CommandRejected("bad signature")
    age = now - int(timestamp)
    if abs(age) > COMMAND_MAX_AGE_S:
        raise CommandRejected(f"stale ({age}s old)")
    if int(timestamp) <= last_timestamp:
        raise CommandRejected("replayed")
    return command.lower(), int(timestamp)


def handle_message(config, command):
    if command == "report":
        publish_snapshot(config)
        return "report published"
    return run_command(command, config)


class CommandListener:
    def __init__(self, config):
        self.config = config
        self.since = int(time.time()) - STARTUP_LOOKBACK_S  # the last message's ID once there is one
        self.seen_ids = set()
        self.last_timestamp = 0
        self.next_snapshot_at = 0

    def run(self):
        wait_s = RECONNECT_MIN_WAIT_S
        while True:
            try:
                with closing(stream_events(self.config["CMD_TOPIC"], self.since)) as events:
                    for event in events:
                        wait_s = RECONNECT_MIN_WAIT_S
                        self.handle_event(event)
            except (CurlError, ValueError, KeyError) as error:
                log(f"disconnected, retrying in {wait_s}s: {error}")
            time.sleep(wait_s)
            wait_s = min(wait_s * 2, RECONNECT_MAX_WAIT_S)

    def handle_event(self, event):
        if event["event"] == "open":
            log("connected to ntfy, waiting for commands")
        elif event["event"] == "message" and event["id"] not in self.seen_ids:
            self.since = event["id"]
            self.seen_ids.add(event["id"])
            self.reply(event["id"], self.answer(event.get("message", "")))
        # Keepalives arrive every 45 s, so this gets checked often enough without a second thread.
        if time.time() >= self.next_snapshot_at:
            self.next_snapshot_at = time.time() + STATUS_INTERVAL_S
            self.send_snapshot()

    def answer(self, text):
        try:
            command, self.last_timestamp = verify_command(
                self.config["CMD_KEY"], text, self.last_timestamp, int(time.time()))
        except CommandRejected as rejection:
            return f"rejected: {rejection}"
        log(f"command {command!r}")
        try:
            return handle_message(self.config, command)
        except (CurlError, ValueError, KeyError) as error:
            return f"{command} failed: {error}"

    # A failed publish must not end the live connection: at ntfy's daily message
    # limit that would stop commands from being read as well.
    def reply(self, command_id, answer):
        log(answer)
        try:
            # The tag tells the sender which command this answers.
            publish(self.config["REPLY_TOPIC"], answer, [f"Tags: {command_id}"])
        except CurlError as error:
            log(f"reply not sent: {error}")

    def send_snapshot(self):
        try:
            publish_snapshot(self.config)
        except (CurlError, ValueError, KeyError) as error:
            log(f"snapshot not sent: {error}")


def main():
    config = parse_config(CONFIG_PATH.read_text())
    if sys.argv[1:] == ["snapshot"]:
        print(encode_snapshot(build_snapshot(config["BMC_PUBKEY_PIN"])))
        return 0
    if len(sys.argv) > 1:
        print(run_command(sys.argv[1], config))
        return 0
    if not config.get("CMD_KEY"):
        log(f"CMD_KEY is not set in {CONFIG_PATH}, refusing to take commands")
        return 1
    CommandListener(config).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
