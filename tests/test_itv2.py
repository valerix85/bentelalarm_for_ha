"""Tests for the ITv2 protocol library (no Home Assistant needed)."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "custom_components" / "bentel_absoluta"))
sys.path.insert(0, str(Path(__file__).parent))

from fake_panel import FakePanel, cmd_bytes  # noqa: E402
from itv2 import events as ev  # noqa: E402
from itv2 import messages as m  # noqa: E402
from itv2.client import AbsolutaClient, AuthenticationFailed, CommandFailed  # noqa: E402
from itv2.const import ArmMode, Cmd  # noqa: E402
from itv2.framing import (  # noqa: E402
    FrameReader,
    Packet,
    crc16_ccitt,
    encode_packet,
    escape,
    unescape,
)

# ---------------------------------------------------------------- framing


def test_crc_ccitt_false_check_value():
    assert crc16_ccitt(b"123456789") == 0x29B1


def test_escape_example_from_spec():
    # spec 3.1.1: 01 7D 91 -> 01 7D 00 91
    assert escape(bytes([0x01, 0x7D, 0x91])) == bytes([0x01, 0x7D, 0x00, 0x91])
    assert unescape(escape(bytes(range(256)))) == bytes(range(256))


def test_simple_ack_layout():
    frame = encode_packet(Packet(5, 9))
    raw = unescape(frame[1:-1])
    assert raw[:3] == bytes([0x04, 5, 9])  # bytes-to-follow == 4 for a simple ACK


def test_roundtrip_and_resync():
    pkt = Packet(0x7E, 0x7F, bytes.fromhex("0812 02 A500 03") + bytes(range(0x70, 0x80)))
    reader = FrameReader()
    out = reader.feed(b"\x00garbage\x7e\x01" + encode_packet(pkt) + encode_packet(Packet(1, 2)))
    assert out[0] == pkt
    assert out[1].is_ack


def test_long_length_prefix():
    pkt = Packet(1, 1, bytes(300))
    assert FrameReader().feed(encode_packet(pkt)) == [pkt]


# ---------------------------------------------------------------- messages


def test_pin_encoding():
    assert m.encode_pin("12345") == bytes([0xA1, 0x23, 0x45])
    assert m.encode_pin("0001") == bytes([0xAA, 0x00, 0x01])
    with pytest.raises(ValueError):
        m.encode_pin("12a4")


def test_guide_examples():
    # Arm partition 3 away: 09 00 04 01 03 02
    assert m.build_arm(3, ArmMode.AWAY) == bytes.fromhex("01 03 02")
    # Output 4 on: 09 02 05 00 01 04 01
    assert m.build_command_output(4, True) == bytes.fromhex("00 01 04 01")
    # Zone status: zone 1 bypassed, zone 2 in alarm
    z = m.parse_zone_status(bytes.fromhex("01 01 01 10 01 80 20") + bytes(14))
    assert z[1].bypassed and not z[1].alarm
    assert z[2].alarm
    assert len(z) == 16
    # Partition status: 4 partitions (1,3,6,8) disarmed and ready
    p = m.parse_partition_status(bytes.fromhex("02 A5 00 03") + bytes.fromhex("020000") * 4)
    assert sorted(p) == [1, 3, 6, 8]
    assert all(s.ready and not s.armed for s in p.values())
    # Command output activation: outputs 4 and 5 on
    assert m.parse_output_activation(bytes.fromhex("00 01 18")) == {4, 5}


def test_datetime_example():
    # spec 5.5: 35 B3 8A C1 == June 1st 2005 06:45:39
    d = m.decode_datetime(bytes.fromhex("35B38AC1"))
    assert (d.year, d.month, d.day, d.hour, d.minute, d.second) == (2005, 6, 1, 6, 45, 39)
    assert m.encode_datetime(d) == bytes.fromhex("35B38AC1")


def test_software_version():
    info = m.PanelInfo()
    m.parse_software_version(bytes.fromhex("35 00 00 1E 02 03 00 B2 01 03 01"), info)
    assert info.firmware == "3.50.30"
    assert info.model == "Absoluta 104"


# ---------------------------------------------------------------- client


async def _started(panel: FakePanel, pin: str = "1234", **kw) -> AbsolutaClient:
    await panel.start()
    client = AbsolutaClient("127.0.0.1", pin, panel.port, poll_interval=0.3, **kw)
    await client.start()
    return client


@pytest.mark.asyncio
async def test_full_session():
    panel = FakePanel()
    client = await _started(panel)
    try:
        assert client.connected
        assert client.info.identifier == "00:03:4F:06:00:03"
        assert client.info.abs_ip_version == "01 00"
        assert client.info.model == "Absoluta 42"
        assert client.user_partitions == [1, 2]
        assert client.user_zones == [1, 2, 3, 5]
        assert client.outputs == [1, 4]
        assert client.remote_commands == [2]
        assert client.zone_labels[5] == "Zona 05"
        assert client.partition_labels[2] == "Area 03"  # offset +1 on the panel
        assert client.arming_mode_labels["A"] == "Modo 01"
        assert set(client.zones) == {1, 2, 3, 5}
        assert client.partitions[1].ready

        # zone opens -> seen at next poll
        panel.zone_raw[3] = 0x01
        await asyncio.sleep(0.8)
        assert client.zones[3].open

        # arming refused while a zone is open
        events = []
        client.add_event_listener(lambda t, d: events.append((t, d)))
        with pytest.raises(CommandFailed):
            await client.arm(1, ArmMode.AWAY)
        await asyncio.sleep(0.2)
        assert ("blocking_condition", {"condition": "mains"}) in events

        panel.zone_raw[3] = 0
        await client.arm(1, ArmMode.AWAY)
        await asyncio.sleep(0.3)
        assert client.partitions[1].armed and client.partitions[1].away
        await client.disarm(0)
        await asyncio.sleep(0.3)
        assert not client.partitions[1].armed

        await client.set_output(4, True)
        await asyncio.sleep(0.2)
        assert 4 in client.outputs_on
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()
    assert any(c == Cmd.EXIT_ACCESS_LEVEL for c, _ in panel.log)


@pytest.mark.asyncio
async def test_wrong_pin():
    panel = FakePanel(pin="9999")
    await panel.start()
    client = AbsolutaClient("127.0.0.1", "1234", panel.port)
    with pytest.raises(AuthenticationFailed):
        await client.connect()
    await panel.stop()


@pytest.mark.asyncio
async def test_multi_zone_fallback_and_zone_request():
    panel = FakePanel(multi_zone_ok=False, send_zone_assignment=False)
    client = await _started(panel, load_labels=False)
    try:
        assert client.user_zones == [1, 2, 3, 5]  # obtained via Command Request 0770
        assert set(client.zones) == {1, 2, 3, 5}
        assert client._single_zone_mode
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_sequence_rollover():
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        for _ in range(300):
            await client.refresh()
        assert client.connected
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_reconnect_after_panel_drop(monkeypatch):
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        import itv2.client as c

        orig_sleep = asyncio.sleep
        monkeypatch.setattr(c.asyncio, "sleep", lambda s: orig_sleep(min(s, 0.05)))
        panel.writer.close()
        for _ in range(100):
            await orig_sleep(0.05)
            if not client.connected:
                break
        assert not client.connected
        for _ in range(100):
            await orig_sleep(0.05)
            if client.connected:
                break
        assert client.connected
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_reconnect_survives_session_end_during_handshake(monkeypatch):
    """The panel ends the session while the client waits for its 060A:
    the supervisor must keep retrying instead of dying silently."""
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        import itv2.client as c

        orig_sleep = asyncio.sleep
        monkeypatch.setattr(c.asyncio, "sleep", lambda s: orig_sleep(min(s, 0.05)))
        panel.end_session_on_open = 2
        panel.writer.close()
        for _ in range(200):
            await orig_sleep(0.05)
            if client.connected and panel.connections >= 4:
                break
        assert panel.connections >= 4
        assert client.connected
        assert client._supervisor is not None and not client._supervisor.done()
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_reconnect_failure_is_logged(monkeypatch, caplog):
    """A failed reconnection is visible without debug logging."""
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        import itv2.client as c

        orig_sleep = asyncio.sleep
        monkeypatch.setattr(c.asyncio, "sleep", lambda s: orig_sleep(min(s, 0.05)))
        await panel.stop()  # ABS-IP unreachable: TCP connection refused
        for _ in range(100):
            await orig_sleep(0.05)
            if "Cannot reconnect to Absoluta" in caplog.text:
                break
        assert "Cannot reconnect to Absoluta" in caplog.text
        assert not client.connected
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_occasional_unanswered_request_keeps_session(monkeypatch):
    """A reply that never comes (transport ACK only) must not drop the session,
    nor switch to single-zone polling; repeated ones still do."""
    import itv2.client as c

    monkeypatch.setattr(c, "APP_TIMEOUT", 0.3)
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        for _ in range(3):  # isolated lost replies, separated by good polls
            panel.drop_replies = 1
            for _ in range(40):
                await asyncio.sleep(0.05)
                if not panel.drop_replies:
                    break
            await asyncio.sleep(1.0)
            assert client.connected
        assert panel.connections == 1
        assert not client._single_zone_mode

        orig_sleep = asyncio.sleep
        monkeypatch.setattr(c.asyncio, "sleep", lambda s: orig_sleep(min(s, 0.05)))
        panel.drop_replies = 1000  # the panel stops answering
        for _ in range(200):
            await orig_sleep(0.05)
            if panel.connections > 1:
                break
        panel.drop_replies = 0
        assert panel.connections > 1
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_full_zone_reply_needs_one_request():
    """When the panel answers with all its zones, a gap in the user zones must
    not cost a second zone request per poll."""
    panel = FakePanel(zones=(1, 2, 3, 5))  # runs 1..3 and 5
    panel.full_zone_reply = True
    client = await _started(panel, load_labels=False)
    try:
        panel.zone_raw[5] = 0x01
        before = len(panel.log)
        await client.refresh()
        zone_reqs = [
            p
            for cmd, p in panel.log[before:]
            if cmd == Cmd.COMMAND_REQUEST and p[1:3] == b"\x08\x11"
        ]
        assert len(zone_reqs) == 1
        assert client.zones[5].open
    finally:
        await client.stop()
        await panel.stop()


def test_labels_total_length_and_per_label_length():
    names = [f"Label {i}".ljust(16).encode() for i in range(1, 9)]
    data = b"".join(names)
    # real Absoluta: data length = total (8 x 16 = 0x80)
    total = m.parse_configuration(bytes.fromhex("01 01 01 01 01 08 01 80") + data)
    # one-at-a-time style: data length = single label
    single = m.parse_configuration(bytes.fromhex("01 01 01 01 01 08 01 10") + data)
    assert total.labels == single.labels == [f"Label {i}" for i in range(1, 9)]
    # guide example: partitions 7..9, 3 labels, total length 0x30
    three = m.parse_configuration(bytes.fromhex("01 03 01 08 01 0A 01 30") + b"".join(names[:3]))
    assert three.labels == ["Label 1", "Label 2", "Label 3"]


async def test_absoluta16_like_panel():
    """Real config seen on an Absoluta 16: radio zones 1-18 and 20 (19 disabled),
    labels returned in blocks, multi-zone answers truncated to 16 zones, and a
    zone in the mask that the panel refuses."""
    zones = [*range(1, 19), 20]
    panel = FakePanel(
        zones=zones,
        partitions=range(1, 9),
        phantom_zones=(25,),
        max_zones_per_reply=16,
        zone_label_limit=16,
    )
    client = await _started(panel)
    try:
        assert client.user_zones == zones
        assert client.invalid_zones == {25}
        assert set(client.zones) == set(zones)
        assert client.zone_labels[16] == "Zona 16"
        assert 17 not in client.zone_labels  # refused by the panel...
        assert client.arming_mode_labels["A"] == "Modo 01"  # ...without losing the rest
        assert client.partition_labels[8] == "Area 09"  # partition 8 -> offset 9
        panel.zone_raw[18] = 0x01
        await asyncio.sleep(0.8)  # zones beyond the truncated answer keep updating
        assert client.zones[18].open
        assert client.connected
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


async def test_zone_bypass_and_optimistic_disarm():
    panel = FakePanel()  # closes the session after log-out, like the real ABS-IP
    client = await _started(panel, load_labels=False)
    states = []
    client.add_listener(lambda: states.append(client.connected))
    try:
        await client.set_zone_bypass(2, True)  # must not raise
        assert client.zones[2].bypassed  # optimistic
        assert panel.zone_raw[2] & 0x80  # applied by the panel at log-out
        for _ in range(60):
            await asyncio.sleep(0.05)
            if panel.connections == 2 and panel.logged_in and client.connected:
                break
        assert panel.connections == 2  # planned, immediate reconnection
        assert False not in states  # never shown as unavailable
        await asyncio.sleep(0.5)
        assert client.zones[2].bypassed

        await client.set_zone_bypass(2, False)
        for _ in range(60):
            await asyncio.sleep(0.05)
            if panel.connections == 3 and client.connected and not client.zones[2].bypassed:
                break
        assert not client.zones[2].bypassed

        await client.arm(1, ArmMode.AWAY)
        await asyncio.sleep(0.3)
        assert client.partitions[1].armed
        await client.disarm(1)
        assert not client.partitions[1].armed
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


async def test_event_log_time_sync_and_partition_zones():
    import datetime as dt

    from itv2 import events as ev

    panel = FakePanel()
    panel.log_event(0x004D)  # arming OK
    client = await _started(panel, load_labels=True)
    try:
        assert client.partition_zones == {1: [1, 3, 5], 2: [2]}
        # our own login ("Riconosciuto Cod") is hidden
        assert [e.text() for e in client.last_events] == ["Inser. eseguito"]
        logged = []
        client.add_event_listener(lambda t, d: logged.append((t, d)))
        panel.log_event(0x1007, who=2)  # zone alarm, zone 3
        panel.log_event(0x3818, where=0x0A)  # restore: panel no battery
        await client.check_events()
        texts = [d["text"] for t, d in logged if t == "log"]
        assert texts == ["Allarme di zona", "Ripristino: Cent.NO batteria"]
        zone_event = next(d for t, d in logged if t == "log" and d["zone"])
        assert zone_event["zone"] == 3 and zone_event["zone_label"] == "Zona 03"
        assert client.last_events[0].restore

        now = dt.datetime(2026, 9, 25, 11, 30, 15)
        await client.sync_time(now)
        assert ev.decode_datetime(panel.panel_time) == now

        panel.zone_raw[3] = 0x01
        panel.zone_raw[2] = 0x01
        await client.refresh()
        assert client.open_zones(1) == [3]
        assert client.open_zones(0) == [2, 3]
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


async def test_rapid_zone_bypass_toggle_waits_for_session():
    """Bypass on then off at once (issue #17): the second one must wait for the
    reconnection, not log out in the middle of the discovery."""
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    states = []
    client.add_listener(lambda: states.append(client.connected))
    try:
        await client.set_zone_bypass(2, True)
        await client.set_zone_bypass(2, False)  # right after, session not ready yet
        for _ in range(100):
            await asyncio.sleep(0.05)
            if panel.connections == 3 and client.connected and not client.zones[2].bypassed:
                break
        await asyncio.sleep(0.3)
        assert panel.connections == 3
        assert not panel.zone_raw[2] & 0x80  # the second change was applied too
        assert not client.zones[2].bypassed
        assert False not in states  # never shown as unavailable
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


async def test_arming_mode_and_bypassed_zones():
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        await client.arm(1, ArmMode.FORCE_CUSTOM_B)
        assert client.arming_mode(1) == ("custom_b", True)  # known as soon as accepted
        await client.arm(1, ArmMode.STAY)
        assert client.arming_mode(1) == ("stay", False)
        for _ in range(60):
            await asyncio.sleep(0.05)
            if client.partitions[1].armed and 1 not in client.arming_requested:
                break
        await asyncio.sleep(0.6)
        assert client.arming_mode(1) == ("stay", False)  # kept while armed
        await client.disarm(1)
        for _ in range(60):
            await asyncio.sleep(0.05)
            if client.arming_mode(1) is None:
                break
        assert client.arming_mode(1) is None  # disarmed: cleared

        assert client.bypassed_zones() == []
        await client.set_zone_bypass(2, True)
        for _ in range(100):  # the panel applies it at log-out; read back after the reconnection
            await asyncio.sleep(0.05)
            if client.connected and client.bypassed_zones():
                break
        assert client.bypassed_zones() == [2]
        assert client.bypassed_zones(2) == [2]  # zone 2 belongs to partition 2
        assert client.bypassed_zones(1) == []
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


async def test_bypass_event_not_hidden_by_own_relogin():
    panel = FakePanel()
    client = await _started(panel, load_labels=True)
    logged = []
    client.add_event_listener(lambda t, d: logged.append(d) if t == "log" else None)
    try:
        await client.set_zone_bypass(3, True)
        for _ in range(60):
            await asyncio.sleep(0.05)
            if client.connected and panel.connections == 2 and client.last_events:
                break
        await asyncio.sleep(0.3)
        await client.check_events()
        assert client.last_events[0].text() == "Esclusa zone"
        assert client.last_events[0].zone == 3
        assert [d["text"] for d in logged] == ["Esclusa zone"]  # login not notified
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_debug_log_redacts_access_code(caplog):
    caplog.set_level("DEBUG", logger="custom_components.bentel_absoluta")
    panel = FakePanel(pin="4711")
    client = await _started(panel, pin="4711")
    try:
        tx = [r.getMessage() for r in caplog.records if r.getMessage().startswith("TX")]
        login = [line for line in tx if line.split(" ", 3)[3].startswith("04 00")]
        assert login and all("<code redacted>" in line for line in login)
        assert not any("47 11" in line for line in tx)
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_zones_polled_first_partitions_when_due():
    """Zones are read before partitions; partitions only when due (start-up,
    notification, zones settled after a change or every PARTITION_POLL_INTERVAL)."""
    panel = FakePanel()
    await panel.start()
    # Slow background polling, so that only the refreshes below are seen
    client = AbsolutaClient("127.0.0.1", "1234", panel.port, poll_interval=30, load_labels=False)
    await client.start()

    # zones 1..3 and 5: two zone requests, then the partitions
    ZONES_THEN_PARTITIONS = [b"\x08\x11", b"\x08\x11", b"\x08\x12"]  # noqa: N806

    def requests(since: int) -> list[bytes]:
        return [p[1:3] for cmd, p in panel.log[since:] if cmd == Cmd.COMMAND_REQUEST]

    try:
        before = len(panel.log)
        await client.refresh()
        await client.refresh()
        assert set(requests(before)) == {b"\x08\x11"}  # no zone change: zones only

        ZONES = [b"\x08\x11", b"\x08\x11"]  # noqa: N806
        panel.zone_raw[2] = 0x01
        before = len(panel.log)
        await client.refresh()
        assert requests(before) == ZONES  # movement: zone reads are not delayed
        assert client.zones[2].open
        panel.zone_raw[3] = 0x01
        before = len(panel.log)
        await client.refresh()
        assert requests(before) == ZONES
        before = len(panel.log)
        await client.refresh()  # zones settled: now the partitions ("ready")
        assert requests(before) == ZONES_THEN_PARTITIONS  # zones first
        before = len(panel.log)
        await client.refresh()
        assert requests(before) == ZONES

        before = len(panel.log)
        client._partitions_due = True  # set by request_refresh() on notifications
        await client.refresh()
        assert requests(before) == ZONES_THEN_PARTITIONS

        client._last_partition_read -= 31  # safety-net interval elapsed
        before = len(panel.log)
        await client.refresh()
        assert requests(before) == ZONES_THEN_PARTITIONS
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_status_timeout_adapts_to_reply_times(monkeypatch):
    """With fast replies a lost one is retried after STATUS_TIMEOUT_MIN, not
    APP_TIMEOUT; the retry itself waits the full APP_TIMEOUT."""
    import itv2.client as c

    monkeypatch.setattr(c, "STATUS_TIMEOUT_MIN", 0.2)
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        assert client._status_timeout(Cmd.ZONE_STATUS) == c.APP_TIMEOUT  # no data yet
        for _ in range(c.STATUS_SAMPLES):
            await client.refresh()
        assert client._status_timeout(Cmd.ZONE_STATUS) < 1.0
        panel.drop_replies = 1
        loop = asyncio.get_running_loop()
        start = loop.time()
        await client.refresh()  # lost reply, retried within the same poll
        assert loop.time() - start < 1.0
        assert client.connected
        client._status_timeouts[Cmd.ZONE_STATUS] = 1  # the retry is adaptive too
        assert client._status_timeout(Cmd.ZONE_STATUS) < 1.0
        client._status_timeouts[Cmd.ZONE_STATUS] = 2  # two in a row: full timeout
        assert client._status_timeout(Cmd.ZONE_STATUS) == c.APP_TIMEOUT
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_two_lost_multi_zone_replies_keep_multi_zone(monkeypatch):
    """Once multi-zone requests were answered, two lost replies in a row are
    counted as unanswered, without switching to single-zone polling."""
    import itv2.client as c

    monkeypatch.setattr(c, "APP_TIMEOUT", 0.3)
    panel = FakePanel()
    await panel.start()
    client = AbsolutaClient("127.0.0.1", "1234", panel.port, poll_interval=30, load_labels=False)
    await client.start()
    try:
        assert client._multi_zone_answered
        panel.drop_replies = 2  # the request and its retry
        with pytest.raises(TimeoutError):
            await client.refresh()
        assert not client._single_zone_mode
        await client.refresh()
        assert client.connected
        assert not client._single_zone_mode
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_unanswered_counter_reset_by_any_reply(monkeypatch):
    """Any answered request resets the unanswered counter, but the same request
    failing again and again still drops the session."""
    import itv2.client as c

    panel = FakePanel()
    await panel.start()
    client = AbsolutaClient("127.0.0.1", "1234", panel.port, poll_interval=30, load_labels=False)
    await client.start()
    try:
        client._unanswered = 2
        await client.refresh()
        assert client._unanswered == 0
        assert c.MAX_UNANSWERED == 3
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_remote_command_on_and_off():
    """Remote command n is output 56 + n; it can be deactivated too (0902 type 02)."""
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        before = len(panel.log)
        await client.trigger_remote_command(2)
        await client.trigger_remote_command(2, on=False)
        sent = [p for cmd, p in panel.log[before:] if cmd == Cmd.COMMAND_OUTPUT]
        assert [p[1:] for p in sent] == [b"\x00\x01\x3a\x01", b"\x00\x01\x3a\x02"]
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_event_log_survives_transient_errors():
    """Once the event log has been read, a refusal (0x19) is transient: it never
    disables the log, three in a row only slow the reads down."""
    import itv2.client as c

    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        assert client._events_initialized
        panel.event_read_errors = 1
        await client.check_events()
        assert client._events_supported
        panel.log_event(0x004D)  # arming OK
        await client.check_events()
        assert client.last_events[0].text() == "Inser. eseguito"
        assert client._events_failures == 0

        panel.event_read_errors = c.EVENTS_MAX_FAILURES
        for _ in range(c.EVENTS_MAX_FAILURES):
            await client.check_events()
        assert client._events_supported
        assert client._last_events_check > asyncio.get_running_loop().time()  # backing off
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_event_log_refused_from_start_is_disabled():
    panel = FakePanel()
    panel.event_read_errors = 100
    panel.event_read_error_code = 0x17  # function not available
    client = await _started(panel, load_labels=False)
    try:
        assert not client._events_supported
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_reconnect_waits_after_session_taken_over(monkeypatch, caplog):
    """BOSS or the mobile app takes the session (060B, then Open Session refused
    with 0x09 "system is locked out"): wait SESSION_ENDED_DELAY before the
    first attempt and SESSION_BUSY_DELAY between refused ones (issue #13)."""
    import itv2.client as c

    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        orig_sleep = asyncio.sleep
        delays: list[float] = []

        async def fake_sleep(s):
            if s >= 1:
                delays.append(s)
            await orig_sleep(min(s, 0.05))

        monkeypatch.setattr(c.asyncio, "sleep", fake_sleep)
        panel.locked_out_on_open = 2
        panel._send(cmd_bytes(Cmd.END_SESSION))  # the app connects
        for _ in range(200):
            await orig_sleep(0.05)
            if client.connected and panel.connections >= 4:
                break
        assert client.connected
        assert delays[:3] == [c.SESSION_ENDED_DELAY, c.SESSION_BUSY_DELAY, c.SESSION_BUSY_DELAY]
        assert "busy with another session" in caplog.text
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_forced_custom_arm_mode_with_open_zone():
    """A custom arm mode is refused (0x01) with an open zone; its forcing
    variant (0x8D..0x90, Usage Guide 0900) arms anyway (issue #14)."""
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        panel.zone_raw[1] = 0x01  # open zone
        with pytest.raises(CommandFailed):
            await client.arm(1, ArmMode.CUSTOM_A)
        await client.arm(1, ArmMode.FORCE_CUSTOM_A)
        sent = [p for cmd, p in panel.log if cmd == Cmd.PARTITION_ARM]
        assert sent[-1][1:] == b"\x01\x01\x8d"
    finally:
        await client.stop()
        await panel.stop()


def test_event_zone_from_expander_where():
    """WHERE = expander-in / on-board zones: WHO is the 0-based zone (issue #11)."""
    rec = bytes.fromhex("6219b5680910073f0a00000001")
    assert ev.parse_event(rec).zone == 11
    rec = bytes.fromhex("6219b5680910070b0900000001")  # panel: no zone
    assert ev.parse_event(rec).zone is None


@pytest.mark.asyncio
async def test_event_log_reads_older_records_when_all_new():
    """More new records than one read: older ones are read until a known one."""
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    logged = []
    client.add_event_listener(lambda t, d: logged.append(d) if t == "log" else None)
    try:
        for zone in range(1, 9):  # 8 new records, one read gets 5
            panel.log_event(0x4000, who=zone - 1)
        await client.check_events()
        assert [d["zone"] for d in logged] == list(range(1, 9))  # chronological, none lost
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_previous_session_login_hidden_after_restart():
    """After an HA restart the login of the previous session (same WHERE/WHO,
    older) is not shown as the last event (issue #11)."""
    panel = FakePanel()
    first = await _started(panel, load_labels=False)
    await first.stop()
    panel.log_event(0x004D)  # arming OK between the two sessions
    second = await _started(panel, load_labels=False)
    try:
        texts = [e.text() for e in second.last_events]
        assert "Riconosciuto Cod" not in texts
        assert texts[0] == "Inser. eseguito"
    finally:
        await second.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_previous_session_login_not_fired_as_event_after_restart():
    """The hidden login of a previous session must not come back as a new event
    at the next read (issue #20: ~5800 events in 15 h)."""
    panel = FakePanel()
    first = await _started(panel, load_labels=False)
    await first.stop()
    panel.log_event(0x004D)  # arming OK between the two sessions
    second = await _started(panel, load_labels=False)
    logged: list[dict] = []
    second.add_event_listener(lambda t, d: logged.append(d) if t == "log" else None)
    try:
        for _ in range(3):
            await second.check_events()
        assert logged == []
        panel.log_event(0x0067)  # a genuinely new record is still fired
        await second.check_events()
        assert len(logged) == 1
        assert "Riconosciuto Cod" not in [e.text() for e in second.last_events]
    finally:
        await second.stop()
        await panel.stop()


def test_arming_refused_zone_from_where_0x7c():
    """"Arming refused" is logged once per open zone with WHERE 0x7C and WHO = the
    0-based zone (issue #20)."""
    refused = ev.PanelEvent(None, 0x0044, 0x7C, 4, (1,), b"")
    assert refused.zone == 5
    # the same WHERE on other events is not a zone
    other = ev.PanelEvent(None, 0x004D, 0x7C, 4, (1,), b"")
    assert other.zone is None


async def test_arming_mode_from_0232_keypad_notification():
    """Arming from a keypad: the 0232 carries the mode but no partition, the
    0230 exit delay that follows tells the partition (issue #17)."""
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        part = sorted(client.user_partitions)[1]
        assert client.arming_mode(part) is None
        panel._send(cmd_bytes(Cmd.ARMING_DISARMING) + bytes.fromhex("00 0f 01 00"))  # custom C
        panel._send(cmd_bytes(Cmd.EXIT_DELAY) + bytes([1, part, 0x80, 0]))
        for _ in range(60):
            await asyncio.sleep(0.05)
            if client.arming_mode(part):
                break
        assert client.arming_mode(part) == ("custom_c", False)
        other = sorted(client.user_partitions)[0]
        assert client.arming_mode(other) is None
        # an exit delay without a fresh 0232 does not take over an old mode
        panel._send(cmd_bytes(Cmd.EXIT_DELAY) + bytes([1, other, 0x80, 0]))
        await asyncio.sleep(0.3)
        client._announced_arm_mode = (client._announced_arm_mode[0], 0.0)
        client.arming_modes.pop(other, None)
        panel._send(cmd_bytes(Cmd.EXIT_DELAY) + bytes([1, other, 0x80, 0]))
        await asyncio.sleep(0.3)
        assert client.arming_mode(other) is None
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_armed_from_home_ours_when_mode_cleared_by_early_status():
    """Partial mode sent by HA: an early 0812 clears the mode, then the 0232 and the
    0230 that follow our own command must not turn it into "panel" (issue #17)."""
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        part = sorted(client.user_partitions)[0]
        await client.arm(1, ArmMode.CUSTOM_C)
        client.arming_modes.pop(part, None)  # what the early 0812 does
        panel._send(cmd_bytes(Cmd.ARMING_DISARMING) + bytes.fromhex("00 0f 01 00"))
        panel._send(cmd_bytes(Cmd.EXIT_DELAY) + bytes([1, part, 0x80, 0]))
        for _ in range(60):
            await asyncio.sleep(0.05)
            if client.armed_from(part):
                break
        assert client.armed_from(part) == "home_assistant"
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_arming_request_survives_early_status_then_expires():
    """An 0812 before the exit delay must not drop "arming" (arming -> disarmed -> arming,
    issue #17); a partition that never arms stops "arming" after ARMING_REQUEST_TTL."""
    from itv2.client import ARMING_REQUEST_TTL

    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        part = sorted(client.user_partitions)[0]
        client.arming_requested.add(part)
        client.arming_modes[part] = int(ArmMode.AWAY)
        client._arming_requested_at[part] = time.monotonic()
        # a status read where the partition is still disarmed: request kept
        client.request_refresh()
        await asyncio.sleep(1.5)
        assert part in client.arming_requested
        assert client.arming_modes.get(part) == int(ArmMode.AWAY)
        # never armed: dropped once the TTL has passed
        client._arming_requested_at[part] = time.monotonic() - ARMING_REQUEST_TTL - 1
        client.request_refresh()
        for _ in range(60):
            await asyncio.sleep(0.05)
            if part not in client.arming_requested:
                break
        assert part not in client.arming_requested
        assert client.arming_modes.get(part) is None
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_disarm_ignores_stale_armed_status():
    """After our disarm an 0812 still showing "armed" must not bring the arming
    attributes back (armed_from home_assistant -> blank -> home_assistant -> null, issue #17)."""
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        await client.arm(1, ArmMode.AWAY)
        for _ in range(60):
            await asyncio.sleep(0.05)
            if client.partitions[1].armed and 1 not in client.arming_requested:
                break
        assert client.armed_from(1) == "home_assistant"
        await client.disarm(1)
        assert client.armed_from(1) is None and client.arming_mode(1) is None
        # stale status (the panel has not reported the disarm yet): still armed away
        client._disarmed_at[1] = time.monotonic()
        panel.part_raw[1] = bytearray(b"\x05\x00\x00")
        panel.push_partition_status()
        await asyncio.sleep(0.5)
        assert not client.partitions[1].armed
        assert client.armed_from(1) is None and client.arming_mode(1) is None
        # the real status (disarmed) follows
        panel.part_raw[1] = bytearray(b"\x02\x00\x00")
        panel.push_partition_status()
        await asyncio.sleep(0.5)
        assert not client.partitions[1].armed and 1 not in client._disarmed_at
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_new_alarm_triggers_event_log_read():
    """A new alarm reads the event log at once (issue #22): the alarm record must not wait for
    the 30 s poll, or a quick disarm leaves it out of the "Last event" sensor."""
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        calls = []
        real = client.read_events

        async def spy(first=0, count=5):
            calls.append(first)
            return await real(first, count)

        client.read_events = spy
        for _ in range(40):  # let a pending read finish
            await asyncio.sleep(0.05)
        client._events_due = False
        client._last_events_check = time.monotonic()
        calls.clear()
        panel.part_raw[1] = bytearray(b"\x05\x01\x00")  # armed away + alarm
        panel.push_partition_status()
        for _ in range(100):
            await asyncio.sleep(0.05)
            if calls:
                break
        assert calls, "event log not read after a new alarm"
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_armed_from_home_assistant_or_panel():
    """Home Assistant arming vs arming announced by the panel (keypad, app, cloud):
    the attribute tells them apart (issue #17)."""
    panel = FakePanel()
    client = await _started(panel, load_labels=False)
    try:
        assert client.armed_from(1) is None
        await client.arm(1, ArmMode.AWAY)
        assert client.armed_from(1) == "home_assistant"
        await client.disarm(1)
        for _ in range(60):
            await asyncio.sleep(0.05)
            if client.arming_mode(1) is None:
                break
        assert client.armed_from(1) is None  # disarmed: cleared
        client._last_ha_arm -= 60  # time passes: what follows is not ours
        # arming started elsewhere: 0232 (custom C) then the 0230 exit delay
        part = sorted(client.user_partitions)[1]
        panel._send(cmd_bytes(Cmd.ARMING_DISARMING) + bytes.fromhex("00 0f 01 00"))
        panel._send(cmd_bytes(Cmd.EXIT_DELAY) + bytes([1, part, 0x80, 0]))
        for _ in range(60):
            await asyncio.sleep(0.05)
            if client.armed_from(part):
                break
        assert client.armed_from(part) == "panel"
        assert client.armed_from(sorted(client.user_partitions)[0]) is None
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


async def test_inhibited_zones_above_16_from_event_log():
    """Zones excluded by a forced arming (zone 17 has no 0811 status on an
    Absoluta 16) are known from the "Zone Inhibit" events (issue #17)."""
    panel = FakePanel()
    client = await _started(panel, load_labels=True)
    try:
        assert client.bypassed_zones() == []
        panel.log_event(0x4002, who=16, parts=(1,))  # zone 17 inhibited
        await client.check_events()
        assert client.bypassed_zones() == [17]
        assert client.bypassed_zones(1) == [17]
        assert client.bypassed_zones(2) == []
        panel.log_event(0x4802, who=16, parts=(1,))  # restore
        await client.check_events()
        assert client.bypassed_zones() == []
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


async def test_arming_mode_applies_to_partitions_armed_without_exit_delay():
    """A custom mode arms more partitions, some without exit delay (issue #17,
    log of 13 Nov: 0232 custom B, 0230 for one partition only, another one just
    appears armed in the next 0812)."""
    panel = FakePanel(partitions=(1, 2, 3))
    client = await _started(panel, load_labels=False)
    try:
        first, second, third = sorted(client.user_partitions)[:3]
        panel._send(cmd_bytes(Cmd.ARMING_DISARMING) + bytes.fromhex("00 0e 01 00"))  # custom B
        panel._send(cmd_bytes(Cmd.EXIT_DELAY) + bytes([1, first, 0x80, 0]))
        panel.part_raw[second][0] = 0x05  # armed away, no exit delay
        panel.push_partition_status()
        for _ in range(60):
            await asyncio.sleep(0.05)
            if client.arming_mode(first) and client.partitions[second].armed:
                break
        assert client.arming_mode(first) == ("custom_b", False)
        assert client.arming_mode(second) == ("custom_b", False)
        assert client.arming_mode(third) is None
        # a partition armed later, with no new 0232, keeps the flags only
        client._announced_arm_mode = (client._announced_arm_mode[0], 0.0)
        panel.part_raw[third][0] = 0x05
        panel.push_partition_status()
        await asyncio.sleep(0.4)
        assert client.arming_mode(third) == ("away", False)
        assert not panel.errors
    finally:
        await client.stop()
        await panel.stop()


async def _armed_custom(panel):
    """Client with partition 1 armed in custom C, event log read once."""
    panel.log_event(0x0015)  # a user entry: not an arming record
    client = await _started(panel, load_labels=False)
    await client.arm(1, ArmMode.CUSTOM_C)
    for _ in range(80):
        await asyncio.sleep(0.05)
        st = client.partitions.get(1)
        if st is not None and st.armed:
            break
    assert client.partitions[1].armed
    await client.check_events()
    return client


def _simulate_restart(client, snapshot):
    client.arming_modes.clear()
    client._arming_origin.clear()
    client.last_events = []
    client._events_initialized = False
    client.load_arming_snapshot(snapshot)


@pytest.mark.asyncio
async def test_arming_mode_restored_after_restart():
    """After an HA restart the panel only says "armed": the saved mode comes back
    when the event log shows no arming / disarming since (issue #17)."""
    panel = FakePanel()
    client = await _armed_custom(panel)
    try:
        snapshot = client.arming_snapshot()
        assert snapshot["modes"] == {"1": int(ArmMode.CUSTOM_C)}
        _simulate_restart(client, snapshot)
        await client.check_events()
        assert client.arming_modes.get(1) == int(ArmMode.CUSTOM_C)
        assert client.armed_from(1) == "home_assistant"
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_arming_mode_not_restored_when_log_shows_new_arming():
    """Armed / disarmed by someone else while HA was down: do not guess the mode."""
    panel = FakePanel()
    client = await _armed_custom(panel)
    try:
        snapshot = client.arming_snapshot()
        _simulate_restart(client, snapshot)
        panel.log_event(0x004D)  # "Arming OK" logged while HA was down
        await client.check_events()
        assert 1 not in client.arming_modes
    finally:
        await client.stop()
        await panel.stop()


@pytest.mark.asyncio
async def test_arming_mode_not_restored_when_partition_disarmed():
    panel = FakePanel()
    client = await _armed_custom(panel)
    try:
        snapshot = client.arming_snapshot()
        await client.disarm(1)
        for _ in range(80):
            await asyncio.sleep(0.05)
            st = client.partitions.get(1)
            if st is not None and not st.armed:
                break
        _simulate_restart(client, snapshot)
        await client.check_events()
        assert 1 not in client.arming_modes
    finally:
        await client.stop()
        await panel.stop()


def test_load_arming_snapshot_ignores_garbage():
    client = AbsolutaClient("127.0.0.1", "1234", 3064)
    for bad in (None, [], {"modes": {"x": "y"}}, {"modes": {}}):
        client.load_arming_snapshot(bad)
        assert client._restore is None


def test_ignorable_event_categories():
    """Option "Last event" ignore (issue #23): categories map to class/code pairs."""
    receipt = ev.parse_event(bytes(5) + (0x007E).to_bytes(2, "big") + bytes(6))
    entry = ev.parse_event(bytes(5) + (0x0015).to_bytes(2, "big") + bytes(6))
    alarm = ev.parse_event(bytes(5) + (0x1007).to_bytes(2, "big") + bytes(6))
    assert receipt.ignored_by(["receipts"]) and not receipt.ignored_by(["datetime"])
    assert entry.ignored_by(["user_entry"]) and not entry.ignored_by(["receipts"])
    queued = ev.parse_event(bytes(5) + (0x0046).to_bytes(2, "big") + bytes(6))
    assert queued.text() == "Evento accodato" and queued.ignored_by(["queued"])
    assert not queued.ignored_by(["receipts", "phone"])
    assert not alarm.ignored_by(list(ev.IGNORABLE_EVENTS))
    assert not receipt.ignored_by([]) and not receipt.ignored_by(["unknown"])


def test_describe_trouble() -> None:
    from itv2.troubles import describe_trouble

    assert describe_trouble(0xF2, 0x22, None, False) == "IP communicator: Communications trouble"
    assert describe_trouble(0xF2, 0x22, 0, True) == "Comunicatore IP: Guasto comunicazioni"
    assert describe_trouble(0x14, 0x86, 2, False) == "Power supply 2: Module low battery"
    # codes that are not in the tables are shown as numbers, never guessed
    assert describe_trouble(0x77, 0xEE, None, False) == "Device 0x77: Trouble 0xEE"
    assert describe_trouble(0x77, 0xEE, None, True) == "Dispositivo 0x77: Guasto 0xEE"


def test_active_troubles_rebuilt_at_every_session() -> None:
    """The panel notifies the troubles present at login, so a new session starts empty."""
    client = AbsolutaClient("127.0.0.1", "1234", 3064)
    client.active_troubles[(0xF2, 0x22, 0)] = "memory"
    client._handle_troubles(bytes.fromhex("01 14 01 86 01 02 01"))
    assert client.active_troubles == {(0xF2, 0x22, 0): "memory", (0x14, 0x86, 2): "trouble"}
    client._handle_troubles(bytes.fromhex("01 f2 01 22 00 00"))
    assert client.active_troubles == {(0x14, 0x86, 2): "trouble"}
    client._reset_session()
    assert client.active_troubles == {}
