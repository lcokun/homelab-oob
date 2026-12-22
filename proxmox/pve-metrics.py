#!/usr/bin/env python3
"""Save what node_exporter doesn't cover on the Proxmox host: the dev VM, its backups, the thin pool and SSD health.

Runs once per call, from pve-metrics.timer, as root. Only reads. Each check stands alone:
one that fails sets its pve_check_success to 0 and the others are still written.
"""
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

VMID = "100"
THIN_POOL = "pve/data"
NVME_DEVICE = "/dev/nvme0n1"
BACKUP_DIR = Path("/var/lib/vz/dump")
METRICS_PATH = Path("/var/lib/prometheus/node-exporter/pve.prom")
COMMAND_TIMEOUT_S = 20
AGENT_TIMEOUT_S = 10


def run(command):
    return subprocess.run(command, capture_output=True, text=True, check=True,
                          timeout=COMMAND_TIMEOUT_S).stdout


def parse_vm_running(status_text):
    fields = dict(line.split(": ", 1) for line in status_text.splitlines()
                  if line.startswith(("status: ", "qmpstatus: ")))
    # A stopped VM is started paused while it's backed up: status says running, qmpstatus doesn't.
    return fields["status"] == "running" and fields.get("qmpstatus") == "running"


def agent_answers():
    """Ask through the host's own channel to the VM, which doesn't touch the VM's network."""
    try:
        return subprocess.run(["qm", "agent", VMID, "ping"], capture_output=True, check=False,
                              timeout=AGENT_TIMEOUT_S).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def vm_metrics():
    running = parse_vm_running(run(["qm", "status", VMID, "--verbose"]))
    metrics = [(f'pve_vm_running{{vmid="{VMID}"}}', int(running))]
    if running:
        metrics.append((f'pve_vm_agent_up{{vmid="{VMID}"}}', int(agent_answers())))
    return metrics


def newest_backup_metrics(backup_dir):
    # An unfinished backup has another suffix, so this only sees complete ones.
    newest = max((path.stat() for path in backup_dir.glob(f"vzdump-qemu-{VMID}-*.vma.zst")),
                 key=lambda stat: stat.st_mtime, default=None)
    return [("pve_backup_newest_timestamp_seconds", int(newest.st_mtime) if newest else 0),
            ("pve_backup_newest_size_bytes", newest.st_size if newest else 0)]


def parse_last_backup_ok(tasks):
    """tasks is Proxmox's list of finished backup tasks; None if there are none yet."""
    if not tasks:
        return None
    status = max(tasks, key=lambda task: task["starttime"])["status"]
    return status == "OK" or status.startswith("WARNINGS")


def backup_metrics():
    metrics = newest_backup_metrics(BACKUP_DIR)
    tasks = json.loads(run(["pvesh", "get", f"/nodes/{socket.gethostname()}/tasks", "--typefilter", "vzdump",
                            "--source", "archive", "--limit", "5", "--output-format", "json"]))
    last_ok = parse_last_backup_ok(tasks)
    if last_ok is not None:
        metrics.append(("pve_backup_last_ok", int(last_ok)))
    return metrics


def parse_thin_pool(report):
    pool = report["report"][0]["lv"][0]
    return [(f'pve_thin_pool_used_ratio{{kind="{kind}"}}', float(pool[f"{kind}_percent"]) / 100)
            for kind in ("data", "metadata")]


def thin_pool_metrics():
    return parse_thin_pool(json.loads(run(
        ["lvs", "--reportformat", "json", "-o", "lv_name,data_percent,metadata_percent", THIN_POOL])))


def parse_ssd(smart_log):
    return [("pve_ssd_critical_warning", smart_log["critical_warning"]["value"]),
            ("pve_ssd_media_errors", smart_log["media_errors"]),
            ("pve_ssd_spare_ratio", smart_log["avail_spare"] / 100),
            ("pve_ssd_spare_threshold_ratio", smart_log["spare_thresh"] / 100),
            ("pve_ssd_wear_ratio", smart_log["percent_used"] / 100)]


def ssd_metrics():
    return parse_ssd(json.loads(run(["nvme", "smart-log", "-o", "json", "--verbose", NVME_DEVICE])))


CHECKS = {"vm": vm_metrics, "backup": backup_metrics, "thin_pool": thin_pool_metrics, "ssd": ssd_metrics}


def collect(checks):
    metrics = []
    for name, check in checks.items():
        try:
            metrics += check()
            succeeded = 1
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError) as error:
            print(f"{name} check failed: {error!r}", file=sys.stderr)
            succeeded = 0
        metrics.append((f'pve_check_success{{check="{name}"}}', succeeded))
    return metrics


def write_metrics(path, metrics):
    # node_exporter only reads *.prom, so it never sees the half-written file.
    temporary = path.with_suffix(".tmp")
    temporary.write_text("".join(f"{name} {value}\n" for name, value in metrics))
    temporary.chmod(0o644)
    temporary.replace(path)


def main():
    metrics = collect(CHECKS)
    metrics.append(("pve_last_run_timestamp_seconds", int(time.time())))
    write_metrics(METRICS_PATH, metrics)
    return 0


if __name__ == "__main__":
    sys.exit(main())
