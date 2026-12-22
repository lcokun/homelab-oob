"""Sample outputs are trimmed from the real host."""
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "pve-metrics.py"


@pytest.fixture(scope="session")
def pve():
    spec = importlib.util.spec_from_file_location("pve_metrics", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("status", "running"), [
    ("cpus: 8\nqmpstatus: running\nstatus: running\n", True),
    ("qmpstatus: stopped\nstatus: stopped\n", False),
    ("qmpstatus: prelaunch\nstatus: running\n", False),
])
def test_vm_running(pve, status, running) -> None:
    assert pve.parse_vm_running(status) is running


def test_stopped_vm_is_not_also_reported_as_hung(pve, monkeypatch) -> None:
    monkeypatch.setattr(pve, "run", lambda command: "qmpstatus: stopped\nstatus: stopped\n")
    monkeypatch.setattr(pve, "agent_answers", lambda: pytest.fail("pinged a stopped VM"))

    assert pve.vm_metrics() == [('pve_vm_running{vmid="100"}', 0)]


def test_agent_timeout_counts_as_no_answer(pve, monkeypatch) -> None:
    def hang(command, **options):
        raise subprocess.TimeoutExpired(command, options["timeout"])

    monkeypatch.setattr(pve.subprocess, "run", hang)

    assert pve.agent_answers() is False


def test_newest_backup_ignores_logs_and_unfinished_files(pve, tmp_path) -> None:
    files = {"vzdump-qemu-100-old.vma.zst": 1000, "vzdump-qemu-100-new.vma.zst": 2000,
             "vzdump-qemu-100-new.log": 3000, "vzdump-qemu-100-next.vma.dat": 4000,
             "vzdump-qemu-101-other.vma.zst": 5000}
    for name, modified in files.items():
        (tmp_path / name).write_text("data")
        os.utime(tmp_path / name, (modified, modified))

    assert dict(pve.newest_backup_metrics(tmp_path)) == {
        "pve_backup_newest_timestamp_seconds": 2000, "pve_backup_newest_size_bytes": 4}


def test_no_backup_at_all_reads_as_very_old(pve, tmp_path) -> None:
    assert dict(pve.newest_backup_metrics(tmp_path))["pve_backup_newest_timestamp_seconds"] == 0


@pytest.mark.parametrize(("statuses", "expected"), [
    ([], None), (["OK"], True), (["WARNINGS: 1"], True), (["OK", "job errors"], False), (["job errors", "OK"], True),
])
def test_last_backup_result_uses_the_latest_task(pve, statuses, expected) -> None:
    tasks = [{"starttime": start, "status": status} for start, status in enumerate(statuses)]

    assert pve.parse_last_backup_ok(tasks) is expected


def test_thin_pool(pve) -> None:
    report = {"report": [{"lv": [{"lv_name": "data", "data_percent": "50.00", "metadata_percent": "1.25"}]}]}

    assert pve.parse_thin_pool(report) == [
        ('pve_thin_pool_used_ratio{kind="data"}', 0.5), ('pve_thin_pool_used_ratio{kind="metadata"}', 0.0125)]


def test_ssd(pve) -> None:
    smart_log = {"critical_warning": {"value": 0, "available_spare": 0}, "avail_spare": 100,
                 "spare_thresh": 10, "percent_used": 8, "media_errors": 0}

    assert dict(pve.parse_ssd(smart_log)) == {
        "pve_ssd_critical_warning": 0, "pve_ssd_media_errors": 0, "pve_ssd_spare_ratio": 1.0,
        "pve_ssd_spare_threshold_ratio": 0.1, "pve_ssd_wear_ratio": 0.08}


def test_one_broken_check_does_not_hide_the_others(pve) -> None:
    def broken():
        raise subprocess.CalledProcessError(1, "nvme")

    metrics = dict(pve.collect({"ssd": broken, "vm": lambda: [("pve_vm_running", 1)]}))

    assert metrics == {'pve_check_success{check="ssd"}': 0, "pve_vm_running": 1, 'pve_check_success{check="vm"}': 1}
