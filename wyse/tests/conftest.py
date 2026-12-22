"""Load the deployed scripts by path: their names have hyphens, so they can't be imported normally."""
import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def load_script(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def watchdog():
    return load_script(REPO / "wyse" / "room-watchdog.py")


@pytest.fixture(scope="session")
def ws_remote():
    return load_script(REPO / "wyse" / "ws-remote.py")


@pytest.fixture(scope="session")
def bmc_metrics():
    return load_script(REPO / "wyse" / "bmc-metrics.py")


@pytest.fixture(scope="session")
def dashboard_commands():
    return load_script(REPO / "dashboard" / "src" / "homelab_dashboard" / "commands.py")
