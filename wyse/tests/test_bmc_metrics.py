import pytest

NOW = 1_800_000_000.7
THERMAL = {
    "Temperatures": [
        {"Name": "TEMP_CPU", "ReadingCelsius": 38},
        {"Name": "TEMP_M.2", "ReadingCelsius": 57},
        {"Name": "TEMP_PCH", "ReadingCelsius": None},
        {"Name": "FSC_INDEX", "ReadingCelsius": 12},
    ],
    "Fans": [{"Name": "FAN6", "Reading": 800}, {"Name": "FAN1", "Reading": None}],
}


def test_renders_only_real_readings(bmc_metrics) -> None:
    samples = [line for line in bmc_metrics.render_metrics({"PowerState": "On"}, THERMAL, NOW).splitlines()
               if not line.startswith("#")]

    assert samples == [
        "bmc_power_on 1",
        'bmc_temperature_celsius{sensor="TEMP_CPU"} 38',
        'bmc_temperature_celsius{sensor="TEMP_M.2"} 57',
        'bmc_fan_rpm{fan="FAN6"} 800',
        "bmc_last_success_timestamp_seconds 1800000000",
    ]


@pytest.mark.parametrize("state", ["Off", "PoweringOn"])
def test_only_on_counts_as_powered(bmc_metrics, state) -> None:
    assert "bmc_power_on 0\n" in bmc_metrics.render_metrics({"PowerState": state}, {}, NOW)


def test_failed_read_keeps_the_old_file(bmc_metrics, monkeypatch, tmp_path) -> None:
    config = tmp_path / "ws-remote.conf"
    config.write_text("BMC_PUBKEY_PIN=WTB9qT4=\n")
    metrics = tmp_path / "bmc.prom"
    metrics.write_text("old\n")

    def refuse(url, pubkey_pin):
        assert pubkey_pin == "WTB9qT4="
        raise bmc_metrics.BmcError("curl exit 28: timed out")

    monkeypatch.setattr(bmc_metrics, "CONFIG_PATH", config)
    monkeypatch.setattr(bmc_metrics, "METRICS_PATH", metrics)
    monkeypatch.setattr(bmc_metrics, "bmc_get", refuse)

    assert bmc_metrics.main() == 1
    assert metrics.read_text() == "old\n"


def test_missing_pin_is_an_error(bmc_metrics) -> None:
    with pytest.raises(bmc_metrics.BmcError, match="BMC_PUBKEY_PIN"):
        bmc_metrics.read_pubkey_pin("CMD_KEY=abc\nBMC_PUBKEY_PIN=\n")


def test_written_file_is_readable_by_node_exporter(bmc_metrics, tmp_path) -> None:
    path = tmp_path / "bmc.prom"
    bmc_metrics.write_metrics(path, "bmc_power_on 1\n")

    assert path.stat().st_mode & 0o777 == 0o644
    assert [file.name for file in tmp_path.iterdir()] == ["bmc.prom"]
