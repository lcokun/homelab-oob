import pytest

PING_OK = """PING 192.168.0.1 (192.168.0.1) 56(84) bytes of data.

--- 192.168.0.1 ping statistics ---
3 packets transmitted, 3 received, 0% packet loss, time 2003ms
rtt min/avg/max/mdev = 1.149/1.241/1.303/0.063 ms
"""
PING_ONE_LOST = PING_OK.replace("3 received, 0%", "2 received, 33.3333%")
PING_ALL_LOST = """PING 192.168.0.1 (192.168.0.1) 56(84) bytes of data.

--- 192.168.0.1 ping statistics ---
3 packets transmitted, 0 received, 100% packet loss, time 2031ms
"""
PING_WITH_ERRORS = PING_ALL_LOST.replace("0 received, 100%", "0 received, +3 errors, 100%")
ROUTE_HEADER = "Iface\tDestination\tGateway\tFlags\n"
LAN_ROUTE = "enp1s0\t0045A8C0\t00000000\t0001\n"
DEFAULT_ROUTE = "enp1s0\t00000000\t0145A8C0\t0003\n"


class StopWatching(Exception):
    pass


@pytest.mark.parametrize(
    ("output", "loss_pct", "avg_ms"),
    [
        (PING_OK, 0, "1.241"),
        (PING_ONE_LOST, 33.3333, "1.241"),
        (PING_ALL_LOST, 100, ""),
        (PING_WITH_ERRORS, 100, ""),
        ("", 100, ""),
    ],
)
def test_parse_ping(watchdog, output, loss_pct, avg_ms) -> None:
    assert watchdog.parse_ping(output) == (loss_pct, avg_ms)


def test_one_lost_ping_is_not_an_outage(watchdog) -> None:
    assert watchdog.parse_ping(PING_ONE_LOST).loss_pct < watchdog.TOTAL_LOSS


def test_default_route_detection(watchdog) -> None:
    assert watchdog.has_default_route(ROUTE_HEADER + DEFAULT_ROUTE + LAN_ROUTE)
    assert not watchdog.has_default_route(ROUTE_HEADER + LAN_ROUTE)
    assert not watchdog.has_default_route(ROUTE_HEADER)


@pytest.fixture
def simulate(watchdog, monkeypatch, tmp_path):
    """Run the watch loop over canned pings on a fake clock; returns (seconds, action) pairs."""

    def run(pings: list[str], route_table: str = ROUTE_HEADER + DEFAULT_ROUTE):
        clock = {"now": 1000.0}
        actions = []
        outputs = iter(pings)
        routes = tmp_path / "route"
        routes.write_text(route_table)

        def next_ping():
            try:
                return watchdog.parse_ping(next(outputs))
            except StopIteration:
                raise StopWatching from None

        def record(name):
            return lambda *args: actions.append((clock["now"] - 1000.0, name))

        monkeypatch.setattr(watchdog, "LOG_PATH", tmp_path / "log")
        monkeypatch.setattr(watchdog, "LINK_LOG_PATH", tmp_path / "loss.csv")
        monkeypatch.setattr(watchdog, "ROUTE_TABLE_PATH", routes)
        monkeypatch.setattr(watchdog, "ping_gateway", next_ping)
        monkeypatch.setattr(watchdog, "restart_uplink_radio", record("wifi"))
        monkeypatch.setattr(watchdog, "reboot_router", record("reboot"))
        monkeypatch.setattr(watchdog, "publish_alert", record("alert"))
        monkeypatch.setattr(watchdog, "run_periodic_checks", lambda *args: None)
        monkeypatch.setattr(watchdog.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(watchdog.time, "sleep", lambda s: clock.update(now=clock["now"] + s))
        with pytest.raises(StopWatching):
            watchdog.watch(watchdog.Config("user", "password", None, "topic"))
        return actions

    return run


def test_outage_restarts_wifi_then_reboots_after_the_cooldown(simulate) -> None:
    actions = simulate([PING_ALL_LOST] * 16 + [PING_OK])

    assert actions == [(240, "wifi"), (840, "reboot"), (960, "alert")]


def test_short_drop_triggers_nothing(simulate) -> None:
    assert simulate([PING_OK] + [PING_ALL_LOST] * 4 + [PING_OK]) == []


def test_partial_loss_triggers_nothing(simulate) -> None:
    assert simulate([PING_ONE_LOST] * 30) == []


def test_missing_default_route_leaves_the_router_alone(simulate) -> None:
    assert simulate([PING_ALL_LOST] * 30, ROUTE_HEADER + LAN_ROUTE) == []
