import json
from types import SimpleNamespace

import pytest

KEY = "test-key"
NOW = 1_800_000_000
BMC_CONFIG = {"BMC_PUBKEY_PIN": "pin"}
PC_CONFIG = {"PC_MAC": "02:00:00:00:00:01", "PC_HOST": "192.0.2.10", "PC_BROADCAST": "192.0.2.255"}


@pytest.fixture
def signed(dashboard_commands):
    return lambda command, timestamp=NOW, key=KEY: dashboard_commands.sign_command(command, key, timestamp)


def test_accepts_a_command_signed_by_the_dashboard(ws_remote, signed) -> None:
    assert ws_remote.verify_command(KEY, signed("on"), 0, NOW + 30) == ("on", NOW)


def test_rejects_unsafe_commands(ws_remote, signed) -> None:
    tampered = signed("status").replace("status", "forceoff")
    cases = {
        "on": "not a signed command",
        f"on {NOW}": "not a signed command",
        signed("on") + " extra": "not a signed command",
        f"on {NOW} é": "not a signed command",
        tampered: "bad signature",
        signed("on", key="other-key"): "bad signature",
        signed("on", NOW - 121): "stale",
        signed("on", NOW + 121): "stale",
    }
    for text, reason in cases.items():
        with pytest.raises(ws_remote.CommandRejected, match=reason):
            ws_remote.verify_command(KEY, text, 0, NOW)


def test_rejects_a_replay(ws_remote, signed) -> None:
    with pytest.raises(ws_remote.CommandRejected, match="replayed"):
        ws_remote.verify_command(KEY, signed("on"), NOW, NOW)


def test_config_skips_comments_and_keeps_equals_signs_in_values(ws_remote) -> None:
    config = ws_remote.parse_config("# CMD_KEY=old\nCMD_KEY=abc\n\nBMC_PUBKEY_PIN=WTB9qT4=\n")

    assert config == {"CMD_KEY": "abc", "BMC_PUBKEY_PIN": "WTB9qT4="}


def test_oversized_snapshot_drops_the_oldest_events(ws_remote) -> None:
    body = ws_remote.encode_snapshot({"events": [str(n) * 1000 for n in range(8)]})

    assert len(body) <= ws_remote.NTFY_MAX_MESSAGE_BYTES
    assert json.loads(body)["events"][-1] == "7" * 1000


def test_unknown_command_never_reaches_the_bmc(ws_remote, monkeypatch) -> None:
    monkeypatch.setattr(ws_remote, "curl", lambda *args: pytest.fail("called the BMC"))

    assert "unknown command" in ws_remote.run_command("reboot", BMC_CONFIG)


@pytest.mark.parametrize(("command", "reset_type"), [("on", "On"), ("off", "GracefulShutdown"), ("forceoff", "ForceOff")])
def test_power_commands_send_the_matching_reset(ws_remote, monkeypatch, command, reset_type) -> None:
    bodies = []
    monkeypatch.setattr(ws_remote, "curl", lambda args, data=None: bodies.append(json.loads(data)) or "204")

    assert ws_remote.run_command(command, BMC_CONFIG) == f"{command} sent ({reset_type})"
    assert bodies == [{"ResetType": reset_type}]


@pytest.fixture
def pc(ws_remote, monkeypatch):
    """Fake the PC: `pc.on` decides whether Apollo answers, `pc.woken` records wake signals."""

    fake = SimpleNamespace(on=False, woken=[])
    monkeypatch.setattr(ws_remote, "curl", lambda *args: pytest.fail("called the BMC"))
    monkeypatch.setattr(ws_remote, "apollo_answers", lambda host: fake.on)
    monkeypatch.setattr(ws_remote, "send_wake_signal", lambda mac, broadcast: fake.woken.append((mac, broadcast)))
    return fake


def test_magic_packet_layout(ws_remote) -> None:
    packet = ws_remote.magic_packet("02:00:00:00:00:01")

    assert len(packet) == 102
    assert packet[:6] == b"\xff" * 6
    assert packet[6:] == bytes([2, 0, 0, 0, 0, 1]) * 16


def test_pc_on_wakes_a_sleeping_pc(ws_remote, pc) -> None:
    assert ws_remote.run_command("pc-on", PC_CONFIG) == "wake signal sent"
    assert pc.woken == [("02:00:00:00:00:01", "192.0.2.255")]


def test_pc_on_does_nothing_when_it_is_already_on(ws_remote, pc) -> None:
    pc.on = True

    assert ws_remote.run_command("pc-on", PC_CONFIG) == "PC is already on"
    assert pc.woken == []


def test_pc_status_never_claims_the_pc_is_off(ws_remote, pc) -> None:
    assert ws_remote.run_command("pc-status", PC_CONFIG).startswith("PC is not answering")
    pc.on = True
    assert ws_remote.run_command("pc-status", PC_CONFIG).startswith("PC is on")


@pytest.mark.parametrize("command", ["pc-on", "pc-status"])
def test_pc_commands_without_settings_explain_what_is_missing(ws_remote, pc, command) -> None:
    assert ws_remote.run_command(command, BMC_CONFIG) == "PC not configured: PC_MAC, PC_HOST, PC_BROADCAST missing"
    assert pc.woken == []


def test_bad_mac_is_reported_instead_of_crashing(ws_remote, monkeypatch) -> None:
    monkeypatch.setattr(ws_remote, "apollo_answers", lambda host: False)

    assert ws_remote.run_command("pc-on", dict(PC_CONFIG, PC_MAC="nonsense")).startswith("pc-on failed")


def test_accepts_signed_pc_commands(ws_remote, signed) -> None:
    assert ws_remote.verify_command(KEY, signed("pc-on"), 0, NOW) == ("pc-on", NOW)
