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


class StopListening(Exception):
    pass


@pytest.fixture
def listen(ws_remote, monkeypatch):
    """Run the listener over canned connections on a fake clock; numbers in a connection advance it."""

    def run(connections, publish=lambda *args: None):
        clock = {"now": NOW}
        seen = SimpleNamespace(since=[], waits=[], commands=[], published=[], snapshots=[])
        remaining = iter(connections)

        def stream(topic, since):
            seen.since.append(since)
            try:
                events = next(remaining)
            except StopIteration:
                raise StopListening from None
            for event in events:
                if isinstance(event, int):
                    clock["now"] += event
                else:
                    yield event
            raise ws_remote.CurlError("curl exit 28: too slow")

        def record_publish(topic, text, headers=()):
            publish(topic, text)
            seen.published.append((topic, text, *headers))

        def record_wait(seconds):
            seen.waits.append(seconds)
            clock["now"] += seconds

        def record_snapshot(config):
            seen.snapshots.append(clock["now"] - NOW)
            record_publish("status", "snapshot")

        monkeypatch.setattr(ws_remote, "stream_events", stream)
        monkeypatch.setattr(ws_remote, "publish", record_publish)
        monkeypatch.setattr(ws_remote, "publish_snapshot", record_snapshot)
        monkeypatch.setattr(ws_remote, "run_command", lambda command, config: seen.commands.append(command) or "done")
        monkeypatch.setattr(ws_remote.time, "time", lambda: clock["now"])
        monkeypatch.setattr(ws_remote.time, "sleep", record_wait)
        with pytest.raises(StopListening):
            ws_remote.CommandListener({"CMD_TOPIC": "cmd", "REPLY_TOPIC": "reply", "CMD_KEY": KEY}).run()
        return seen

    return run


OPEN = {"event": "open", "id": "o"}
KEEPALIVE = {"event": "keepalive", "id": "k"}


def message(text, message_id="m1"):
    return {"event": "message", "id": message_id, "message": text}


def test_a_command_is_answered_once_across_a_reconnect(listen, signed) -> None:
    seen = listen([[OPEN, KEEPALIVE, message(signed("status"))], [OPEN, message(signed("status"))]])

    assert seen.commands == ["status"]
    assert [reply for reply in seen.published if reply[0] == "reply"] == [("reply", "done", "Tags: m1")]
    assert seen.since == [NOW - 45, "m1", "m1"]


def test_reconnect_wait_grows_and_resets_once_connected(listen) -> None:
    seen = listen([[], [], [], [], [], [OPEN], []])

    assert seen.waits == [5, 10, 20, 40, 60, 5, 10]


def test_snapshots_go_out_every_half_hour_on_keepalives(listen) -> None:
    seen = listen([[OPEN] + [45, KEEPALIVE] * 81])

    assert seen.snapshots == [0, 1800, 3600]


def test_failing_publishes_do_not_stop_commands(ws_remote, listen, signed) -> None:
    def refuse(topic, text):
        raise ws_remote.CurlError("curl exit 22: 429")

    seen = listen([[OPEN, message(signed("on")), message(signed("status", NOW + 1), "m2")]], publish=refuse)

    assert seen.commands == ["on", "status"]
    assert seen.waits == [5]


def test_bmc_failure_is_reported_to_the_sender(ws_remote, monkeypatch, signed) -> None:
    def unreachable(command, config):
        raise ws_remote.CurlError("curl exit 28: timed out")

    monkeypatch.setattr(ws_remote, "run_command", unreachable)
    monkeypatch.setattr(ws_remote.time, "time", lambda: NOW)

    assert ws_remote.CommandListener({"CMD_KEY": KEY}).answer(signed("on")) == "on failed: curl exit 28: timed out"


def test_stream_yields_lines_then_raises_when_curl_exits(ws_remote, monkeypatch) -> None:
    monkeypatch.setattr(ws_remote, "LIVE_CURL", ["sh", "-c", """echo '{"event":"open"}'; echo gone >&2; exit 28"""])
    events = ws_remote.stream_events("topic", 0)

    assert next(events) == {"event": "open"}
    with pytest.raises(ws_remote.CurlError, match="curl exit 28: gone"):
        next(events)
