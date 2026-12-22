#!/usr/bin/env python3
"""Save the workstation BMC's power state, temperatures and fan speeds for Prometheus.

Runs once per call, from bmc-metrics.timer. node_exporter serves the file it writes.
Separate from ws-remote.py so a slow BMC can't delay a power command. If the BMC can't
be read the old file stays, and bmc_last_success_timestamp_seconds shows its age.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

CURL = ["curl", "-sS", "-f", "-m", "15"]
CONFIG_DIR = Path("/etc/homelab-oob")
CONFIG_PATH = CONFIG_DIR / "ws-remote.conf"
BMC_NETRC = CONFIG_DIR / "bmc.netrc"
BMC_SYSTEM_URL = "https://192.168.69.33/redfish/v1/Systems/Self"
BMC_THERMAL_URL = "https://192.168.69.33/redfish/v1/Chassis/Self/Thermal"
TEMPERATURE_PREFIX = "TEMP_"  # skips FSC_INDEX, which is a fan-control input
METRICS_PATH = Path("/var/lib/homelab-oob/metrics/bmc.prom")


class BmcError(Exception):
    pass


def read_pubkey_pin(config_text):
    for line in config_text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "BMC_PUBKEY_PIN" and value.strip():
            return value.strip()
    raise BmcError(f"BMC_PUBKEY_PIN is not set in {CONFIG_PATH}")


def bmc_get(url, pubkey_pin):
    # Self-signed certificate: -k skips normal verification and the pinned key replaces it.
    process = subprocess.run(
        CURL + ["-k", "--pinnedpubkey", f"sha256//{pubkey_pin}", "--netrc-file", str(BMC_NETRC), url],
        capture_output=True, text=True, check=False)
    if process.returncode != 0:
        raise BmcError(f"curl exit {process.returncode}: {process.stderr.strip()}")
    return json.loads(process.stdout)


def render_metrics(system, thermal, now):
    lines = ["# TYPE bmc_power_on gauge", f"bmc_power_on {int(system['PowerState'] == 'On')}",
             "# TYPE bmc_temperature_celsius gauge"]
    # Only sensors that are wired up report a reading; the rest are "Absent".
    lines += [f'bmc_temperature_celsius{{sensor="{t["Name"]}"}} {t["ReadingCelsius"]}'
              for t in thermal.get("Temperatures", [])
              if t["Name"].startswith(TEMPERATURE_PREFIX) and t.get("ReadingCelsius") is not None]
    lines.append("# TYPE bmc_fan_rpm gauge")
    lines += [f'bmc_fan_rpm{{fan="{f["Name"]}"}} {f["Reading"]}'
              for f in thermal.get("Fans", []) if f.get("Reading") is not None]
    lines += ["# TYPE bmc_last_success_timestamp_seconds gauge",
              f"bmc_last_success_timestamp_seconds {int(now)}"]
    return "\n".join(lines) + "\n"


def write_metrics(path, text):
    # node_exporter only reads *.prom, so it never sees the half-written file.
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text)
    temporary.chmod(0o644)
    temporary.replace(path)


def main():
    try:
        pubkey_pin = read_pubkey_pin(CONFIG_PATH.read_text())
        system = bmc_get(BMC_SYSTEM_URL, pubkey_pin)
        thermal = bmc_get(BMC_THERMAL_URL, pubkey_pin)
        write_metrics(METRICS_PATH, render_metrics(system, thermal, time.time()))
    except (BmcError, OSError, ValueError, KeyError) as error:
        print(f"BMC not read: {error!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
