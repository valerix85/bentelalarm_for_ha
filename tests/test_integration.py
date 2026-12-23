"""Home Assistant tests: config flow + setup against the simulated panel.

Requires pytest-homeassistant-custom-component (skipped otherwise).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

sys.path.insert(0, str(Path(__file__).parents[1] / "custom_components" / "bentel_absoluta"))
sys.path.insert(0, str(Path(__file__).parent))

from fake_panel import FakePanel, cmd_bytes  # noqa: E402
from homeassistant import config_entries  # noqa: E402
from homeassistant.const import CONF_HOST, CONF_PORT  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.bentel_absoluta.const import CONF_PIN, DOMAIN  # noqa: E402
from custom_components.bentel_absoluta.itv2.const import ArmMode, Cmd  # noqa: E402
from custom_components.bentel_absoluta.itv2.messages import PartitionStatus, ZoneStatus  # noqa: E402


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def expected_lingering_tasks() -> bool:
    return True


@pytest.fixture
async def panel(socket_enabled):
    fake = FakePanel()
    await fake.start()
    yield fake
    await fake.stop()


async def test_config_flow(hass: HomeAssistant, panel: FakePanel) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "0000"}
    )
    assert result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "12a"}
    )
    assert result["errors"] == {CONF_PIN: "invalid_pin"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Bentel Absoluta 42"
    assert result["result"].unique_id == "00:03:4f:06:00:03"
    await hass.async_block_till_done()
    await asyncio.sleep(0.5)
    await hass.config_entries.async_unload(result["result"].entry_id)


async def test_config_flow_same_host_aborts(hass: HomeAssistant) -> None:
    """A second entry for the same ABS-IP is refused before connecting."""
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="192.168.1.150",
        data={CONF_HOST: "192.168.1.150", CONF_PORT: 3064, CONF_PIN: "1234"},
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.168.1.150", CONF_PORT: 3064, CONF_PIN: "5678"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_setup_and_control(hass: HomeAssistant, panel: FakePanel) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 2},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    states = {s.entity_id: s for s in hass.states.async_all()}
    area = states["alarm_control_panel.bentel_absoluta_42_area_02"]
    assert area.state == "disarmed"
    assert states["binary_sensor.bentel_absoluta_42_zona_01"].state == "off"
    assert states["switch.bentel_absoluta_42_uscita_04"].state == "off"
    assert "button.bentel_absoluta_42_uscita_52" in states  # remote command 2 (label offset 50)
    off = er.async_get(hass).async_get("button.bentel_absoluta_42_uscita_52_off")
    assert off is not None and off.disabled_by is not None  # OFF button disabled by default
    assert states["binary_sensor.bentel_absoluta_42_connection"].state == "on"
    assert "button.bentel_absoluta_42_arm_mode_modo_01" in states
    forced = er.async_get(hass).async_get("button.bentel_absoluta_42_arm_mode_modo_01_forced")
    assert forced is not None and forced.disabled_by is not None  # disabled by default

    await hass.services.async_call(
        "alarm_control_panel",
        "alarm_arm_away",
        {"entity_id": "alarm_control_panel.bentel_absoluta_42_area_02"},
        blocking=True,
    )
    await asyncio.sleep(0.3)
    await hass.async_block_till_done()
    assert hass.states.get("alarm_control_panel.bentel_absoluta_42_area_02").state == "armed_away"

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.bentel_absoluta_42_uscita_04"}, blocking=True
    )
    await asyncio.sleep(0.2)
    assert hass.states.get("switch.bentel_absoluta_42_uscita_04").state == "on"

    panel.zone_raw[1] = 0x01
    await asyncio.sleep(2.5)
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.bentel_absoluta_42_zona_01").state == "on"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not panel.errors


async def test_arm_modes_option(hass: HomeAssistant, panel: FakePanel) -> None:
    from homeassistant.components.alarm_control_panel import AlarmControlPanelEntityFeature as F

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    eid = "alarm_control_panel.bentel_absoluta_42_area_02"
    # default: only "armed" (away) besides disarm
    assert hass.states.get(eid).attributes["supported_features"] == F.ARM_AWAY

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"poll_interval": 5, "arm_modes": [], "require_code": False}
    )
    assert result["errors"] == {"arm_modes": "no_arm_mode"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"poll_interval": 5, "arm_modes": ["away", "home"], "require_code": False},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    await asyncio.sleep(0.5)
    await hass.async_block_till_done()
    assert hass.states.get(eid).attributes["supported_features"] == F.ARM_AWAY | F.ARM_HOME

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_global_panel(hass: HomeAssistant, panel: FakePanel) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 2},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    glob = "alarm_control_panel.bentel_absoluta_42_all_partitions"
    area2 = "alarm_control_panel.bentel_absoluta_42_area_02"
    assert hass.states.get(glob).state == "disarmed"

    # one command arms every partition (partition 0)
    await hass.services.async_call(
        "alarm_control_panel", "alarm_arm_away", {"entity_id": glob}, blocking=True
    )
    await asyncio.sleep(0.4)
    await hass.async_block_till_done()
    assert all(panel.part_raw[p][0] & 0x01 for p in panel.partitions)
    assert hass.states.get(glob).state == "armed_away"

    # disarm a single partition -> global shows partially armed
    await hass.services.async_call(
        "alarm_control_panel", "alarm_disarm", {"entity_id": area2}, blocking=True
    )
    await asyncio.sleep(0.4)
    await hass.async_block_till_done()
    state = hass.states.get(glob)
    assert state.state == "armed_custom_bypass"
    assert state.attributes["partially_armed"] is True
    assert state.attributes["disarmed_partitions"] == ["Area 02"]

    await hass.services.async_call(
        "alarm_control_panel", "alarm_disarm", {"entity_id": glob}, blocking=True
    )
    await asyncio.sleep(0.4)
    await hass.async_block_till_done()
    assert hass.states.get(glob).state == "disarmed"
    assert not any(panel.part_raw[p][0] & 0x01 for p in panel.partitions)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_global_panel_arming_attributes(hass: HomeAssistant, panel: FakePanel) -> None:
    """The all-partitions entity lists what each arming partition is doing and the bypassed zones."""
    panel.zone_raw[3] = 0x80  # zone 3 bypassed
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 2},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    glob = "alarm_control_panel.bentel_absoluta_42_all_partitions"
    client = entry.runtime_data

    state = hass.states.get(glob)
    assert state.attributes["arming_modes"] == {}
    assert state.attributes["armed_from"] is None
    assert state.attributes["arming_partitions"] == []
    assert state.attributes["armed_from_partitions"] == {}
    assert state.attributes["bypassed_zone_names"] == [client.zone_labels.get(3, "3")]

    # two partitions are arming, one forced
    first, second = sorted(client.user_partitions)[:2]
    client.arming_requested.update({first, second})
    client.arming_modes.update({first: int(ArmMode.AWAY), second: int(ArmMode.FORCE_CUSTOM_B)})
    client._arming_origin.update({first: "home_assistant", second: "panel"})
    client._notify()
    await hass.async_block_till_done()
    state = hass.states.get(glob)
    assert state.state == "arming"
    names = client.partition_labels
    assert state.attributes["arming_modes"] == {
        names.get(first, str(first)): "away",
        names.get(second, str(second)): "custom_b",
    }
    assert state.attributes["armed_from"] == "mixed"
    assert state.attributes["arming_partitions"] == [
        names.get(first, str(first)),
        names.get(second, str(second)),
    ]
    assert state.attributes["armed_from_partitions"] == {
        names.get(first, str(first)): "home_assistant",
        names.get(second, str(second)): "panel",
    }

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_global_panel_alarm_attributes(hass: HomeAssistant, panel: FakePanel) -> None:
    """The all-partitions entity names the partitions and zones with an alarm or alarm memory."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 2},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    glob = "alarm_control_panel.bentel_absoluta_42_all_partitions"
    client = entry.runtime_data
    attrs = hass.states.get(glob).attributes
    assert attrs["alarm_partitions"] == []
    assert attrs["alarm_zones"] == []

    part = sorted(client.user_partitions)[0]
    client.zones[2] = ZoneStatus(0x40)  # alarm in memory
    client.zones[5] = ZoneStatus(0x20)  # alarm in progress
    client.partitions[part] = PartitionStatus(bytes([0x02, 0x10, 0x00]))  # alarm memory
    client._notify()
    await hass.async_block_till_done()
    attrs = hass.states.get(glob).attributes
    names = client.partition_labels
    assert attrs["alarm_partitions"] == [names.get(part, str(part))]
    assert attrs["alarm_zones"] == [
        client.zone_labels.get(2, "2"),
        client.zone_labels.get(5, "5"),
    ]

    # after "clear alarm memory" both lists are empty again
    client.zones[2] = ZoneStatus(0)
    client.zones[5] = ZoneStatus(0)
    client.partitions[part] = PartitionStatus(bytes([0x02, 0x00, 0x00]))
    client._notify()
    await hass.async_block_till_done()
    attrs = hass.states.get(glob).attributes
    assert attrs["alarm_partitions"] == []
    assert attrs["alarm_zones"] == []

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_arm_refused_open_zone(hass: HomeAssistant, panel: FakePanel) -> None:
    from homeassistant.exceptions import HomeAssistantError

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 2},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    panel.zone_raw[3] = 0x01  # a window left open
    # the real panel arms the ready partitions up to ~4 s after refusing
    panel.partial_arm_delay = 3.0
    await asyncio.sleep(2.5)
    with pytest.raises(HomeAssistantError) as exc:
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_away",
            {"entity_id": "alarm_control_panel.bentel_absoluta_42_all_partitions"},
            blocking=True,
        )
    # zone 3 is in partition 1: the panel still arms partition 2 (0502 0x01)
    assert exc.value.translation_key == "arm_partial_open_zones"
    assert exc.value.translation_placeholders == {
        "armed": "Area 03",
        "not_armed": "Area 02",
        "zones": "Zona 03",
    }
    await hass.async_block_till_done()
    assert hass.states.get("alarm_control_panel.bentel_absoluta_42_area_02").state == "disarmed"
    assert hass.states.get("alarm_control_panel.bentel_absoluta_42_area_03").state in (
        "arming",
        "armed_away",
    )

    # a single partition with an open zone is refused as a whole
    with pytest.raises(HomeAssistantError) as exc:
        await hass.services.async_call(
            "alarm_control_panel",
            "alarm_arm_away",
            {"entity_id": "alarm_control_panel.bentel_absoluta_42_area_02"},
            blocking=True,
        )
    assert exc.value.translation_key == "arm_failed_open_zones"
    assert exc.value.translation_placeholders == {"zones": "Zona 03"}
    assert hass.states.get("alarm_control_panel.bentel_absoluta_42_area_02").state == "disarmed"
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_new_features(hass: HomeAssistant, panel: FakePanel) -> None:
    from homeassistant.helpers import entity_registry as er

    await hass.config.async_update(language="it")
    panel.log_event(0x004D)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        version=1,
        minor_version=1,
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 2, "arm_modes": ["away", "forced"]},
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    # an old (<=0.2.6) per-partition sensor, created enabled
    old = registry.async_get_or_create(
        "binary_sensor", DOMAIN, "00:03:4f:06:00:03_partition_1_trouble", config_entry=entry
    )
    assert old.disabled_by is None
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.minor_version == 2
    assert registry.async_get(old.entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION

    # last event sensor (Italian text)
    sensors = [s for s in hass.states.async_all("sensor") if s.entity_id.endswith("ultimo_evento")]
    assert len(sensors) == 1 and sensors[0].state == "Inser. eseguito"
    # "Last problem": nothing yet (no alarm, tamper or fault in the log)
    problem = next(s for s in hass.states.async_all("sensor") if s.entity_id.endswith("ultimo_problema"))
    assert problem.state == "unknown"

    # log events are fired on the bus
    fired = []
    hass.bus.async_listen("bentel_absoluta_event", lambda e: fired.append(e.data))
    panel.log_event(0x1007, who=2)
    await entry.runtime_data.check_events()
    await hass.async_block_till_done()
    assert any(d["type"] == "log" and d["zone"] == 3 for d in fired)

    # an arming notification (0232, custom B) is fired as type "arming" with the mode in "mode"
    panel._send(cmd_bytes(Cmd.ARMING_DISARMING) + bytes.fromhex("00 0e 01 00"))
    for _ in range(40):
        await asyncio.sleep(0.05)
        if any(d["type"] == "arming" for d in fired):
            break
    await hass.async_block_till_done()
    assert any(d["type"] == "arming" and d["mode"] == "custom_b" for d in fired)
    assert hass.states.get(sensors[0].entity_id).state.startswith("Allarme di zona")

    # undocumented codes (class 0 code 0x0D) do not replace the last event
    panel.log_event(0x000D)
    await entry.runtime_data.check_events()
    await hass.async_block_till_done()
    state = hass.states.get(sensors[0].entity_id)
    assert state.state.startswith("Allarme di zona")
    assert state.attributes["recent"][0] == "Generico 0x0D"
    # delivery receipts (class 0 code 0x7E "Push Event OK") do not replace the alarm either (#22)
    panel.log_event(0x007E)
    await entry.runtime_data.check_events()
    await hass.async_block_till_done()
    state = hass.states.get(sensors[0].entity_id)
    assert state.state.startswith("Allarme di zona")
    assert state.attributes["recent"][0] == "Evento Push OK"
    # ... even when undocumented codes fill the whole window of recent records
    for _ in range(12):
        panel.log_event(0x000D)
        panel.log_event(0x080D)  # restore
    await entry.runtime_data.check_events()
    await hass.async_block_till_done()
    state = hass.states.get(sensors[0].entity_id)
    assert all(r.endswith("0x0D") for r in state.attributes["recent"])
    assert state.state.startswith("Allarme di zona")

    # forced arming offered as custom bypass and works with an open zone
    panel.zone_raw[3] = 0x01
    glob = next(
        s.entity_id
        for s in hass.states.async_all("alarm_control_panel")
        if s.attributes.get("armed_partitions") is not None
    )
    await hass.services.async_call(
        "alarm_control_panel", "alarm_arm_custom_bypass", {"entity_id": glob}, blocking=True
    )
    assert panel.log[-1][0] == 0x0900 and panel.log[-1][1][-1] == 0x82

    # clock sync button
    button = next(s.entity_id for s in hass.states.async_all("button") if "orologio" in s.entity_id)
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    assert panel.panel_time is not None

    # clear call queue button: User Activity 0912 type 0x09, partition 0
    queue = next(
        s.entity_id for s in hass.states.async_all("button") if "coda_chiamate" in s.entity_id
    )
    await hass.services.async_call("button", "press", {"entity_id": queue}, blocking=True)
    activity = [p for cmd, p in panel.log if cmd == 0x0912][-1]
    assert activity[-2:] == bytes([0x00, 0x09])

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("options", "arm_code", "disarm_code", "buttons", "bypass"),
    [
        ({}, False, False, True, True),
        ({"require_code": True}, True, True, False, False),  # entries before 0.3.26
        ({"require_code": True, "require_code_arm": True}, True, True, False, False),
        ({"require_code": True, "require_code_arm": False}, False, True, True, False),
    ],
)
async def test_require_code_options(
    hass: HomeAssistant, panel: FakePanel, options, arm_code, disarm_code, buttons, bypass
) -> None:
    """Code for disarm only (issue #15): arming and arm mode buttons need no PIN,
    disarm does, zone bypass switches stay hidden."""
    from homeassistant.exceptions import ServiceValidationError

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 5, "arm_modes": ["away"], **options},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    eid = "alarm_control_panel.bentel_absoluta_42_area_02"
    attrs = hass.states.get(eid).attributes
    assert attrs["code_arm_required"] is arm_code
    assert (attrs["code_format"] is not None) is disarm_code
    assert (
        "button.bentel_absoluta_42_arm_mode_modo_01" in hass.states.async_entity_ids()
    ) is buttons
    has_bypass = any(
        e.startswith("switch.") and "bypass" in e for e in hass.states.async_entity_ids()
    )
    assert has_bypass is bypass
    if disarm_code:
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                "alarm_control_panel", "alarm_disarm", {"entity_id": eid}, blocking=True
            )
    if not arm_code:
        await hass.services.async_call(
            "alarm_control_panel", "alarm_arm_away", {"entity_id": eid}, blocking=True
        )
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_arm_buttons_mapped_to_panel_modes(hass: HomeAssistant, panel: FakePanel) -> None:
    """Away / Home / Night can send forced or customised modes (issue #18)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={
            "poll_interval": 5,
            "arm_modes": ["away", "home", "night"],
            "require_code": True,
            "require_code_arm": True,
            "arm_away_as": "custom_c_forced",
            "arm_home_as": "default_forced",
            "arm_night_as": "custom_a",
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    eid = "alarm_control_panel.bentel_absoluta_42_area_02"
    for service, last_byte in (
        ("alarm_arm_away", 0x8F),
        ("alarm_arm_home", 0x81),
        ("alarm_arm_night", 0x0D),
    ):
        await hass.services.async_call(
            "alarm_control_panel",
            service,
            {"entity_id": eid, "code": "1234"},
            blocking=True,
        )
        assert panel.log[-1][0] == 0x0900 and panel.log[-1][1][-1] == last_byte, service

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not panel.errors


def test_arm_mode_for_defaults() -> None:
    from custom_components.bentel_absoluta.const import arm_mode_for
    from custom_components.bentel_absoluta.itv2.const import ArmMode

    assert arm_mode_for({}, "arm_away_as", ArmMode.AWAY) is ArmMode.AWAY
    assert arm_mode_for({"arm_away_as": "default_forced"}, "arm_away_as", ArmMode.AWAY) == 0x82
    assert (
        arm_mode_for({"arm_night_as": "default_forced"}, "arm_night_as", ArmMode.INSTANT_STAY)
        == ArmMode.FORCE_INSTANT_STAY
    )
    assert (
        arm_mode_for({"arm_home_as": "custom_d"}, "arm_home_as", ArmMode.STAY) is ArmMode.CUSTOM_D
    )
    assert arm_mode_for({"arm_home_as": "bogus"}, "arm_home_as", ArmMode.STAY) is ArmMode.STAY


async def test_last_event_ignore_option(hass: HomeAssistant, panel: FakePanel) -> None:
    """Issue #23: the categories ignored by "Last event" come from the options."""
    panel.log_event(0x1007, who=2)  # zone alarm
    panel.log_event(0x0023)  # date/time change
    panel.log_event(0x007E)  # push OK (delivery receipt)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 2, "last_event_ignore": ["receipts", "datetime"]},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    sensor = next(
        e for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == "sensor" and e.unique_id.endswith("_last_event")
    )
    assert hass.states.get(sensor.entity_id).state.startswith("Zone alarm")
    assert await hass.config_entries.async_unload(entry.entry_id)

    # default (only receipts): the date/time change is the newest shown record
    entry2 = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:04",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 2},
    )
    entry2.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry2.entry_id)
    await hass.async_block_till_done()
    sensor2 = next(
        e for e in er.async_entries_for_config_entry(er.async_get(hass), entry2.entry_id)
        if e.domain == "sensor" and e.unique_id.endswith("_last_event")
    )
    assert hass.states.get(sensor2.entity_id).state == "date/time change"
    assert await hass.config_entries.async_unload(entry2.entry_id)


async def test_last_problem_sensor(hass: HomeAssistant, panel: FakePanel) -> None:
    """Issue #17: "Last problem" keeps the last alarm / tamper / fault (restores too) and
    is not replaced by normal events; it is restored after a restart."""
    panel.log_event(0x305E)  # fault: IP network failure
    panel.log_event(0x0023)  # date/time change (normal event)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 2},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    reg = er.async_get(hass)
    entries = er.async_entries_for_config_entry(reg, entry.entry_id)
    problem_id = next(e.entity_id for e in entries if e.unique_id.endswith("_last_problem"))
    event_id = next(e.entity_id for e in entries if e.unique_id.endswith("_last_event"))

    state = hass.states.get(problem_id)
    assert state.state == "IP Net. fail"
    assert state.attributes["class"] == 3 and state.attributes["restore"] is False
    assert state.attributes["event_id"] == "0x305E"
    assert hass.states.get(event_id).state == "date/time change"

    # normal events do not replace it
    panel.log_event(0x0023)
    await entry.runtime_data.check_events()
    await hass.async_block_till_done()
    assert hass.states.get(problem_id).state == "IP Net. fail"

    # a zone alarm replaces it, the restore of the fault is a problem record too
    panel.log_event(0x1007, who=2)
    await entry.runtime_data.check_events()
    await hass.async_block_till_done()
    state = hass.states.get(problem_id)
    assert state.state.startswith("Zone alarm") and state.attributes["class"] == 1
    panel.log_event(0x385E)
    await entry.runtime_data.check_events()
    await hass.async_block_till_done()
    state = hass.states.get(problem_id)
    assert state.state == "Restore: IP Net. fail" and state.attributes["restore"] is True
    assert [r["event_id"] for r in state.attributes["recent"]] == ["0x385E", "0x1007", "0x305E"]

    # more than the window of 5 normal records: still remembered
    for _ in range(8):
        panel.log_event(0x0023)
    await entry.runtime_data.check_events()
    await hass.async_block_till_done()
    assert hass.states.get(problem_id).state == "Restore: IP Net. fail"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_active_problems_sensor(hass: HomeAssistant, panel: FakePanel) -> None:
    """Issue #17: "Active problems" follows the 0823 trouble notifications (restore removes)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 2},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entity_id = next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.unique_id.endswith("_active_problems")
    )
    assert hass.states.get(entity_id).state == "OK"
    assert hass.states.get(entity_id).attributes["count"] == 0

    async def notify(payload: str, expected) -> None:
        panel._send(cmd_bytes(Cmd.TROUBLE_DETAIL_NOTIFICATION) + bytes.fromhex(payload))
        for _ in range(40):
            await asyncio.sleep(0.05)
            if expected(hass.states.get(entity_id)):
                break
        await hass.async_block_till_done()

    # IP communicator, communications trouble, in memory (as seen on an Absoluta 16)
    await notify("01 f2 01 22 00 02", lambda s: s.state != "OK")
    state = hass.states.get(entity_id)
    assert state.state == "IP communicator: Communications trouble (in memory)"
    assert state.attributes["count"] == 1
    assert state.attributes["problems"][0]["status"] == "memory"
    # a second, active trouble (power supply 2, module low battery)
    await notify("01 14 01 86 01 02 01", lambda s: s.attributes["count"] == 2)
    state = hass.states.get(entity_id)
    assert state.attributes["count"] == 2
    assert "Power supply 2: Module low battery" in state.state
    # restores (status 0) remove them, also the one sent after a reset
    await notify("01 f2 01 22 00 00", lambda s: s.attributes["count"] == 1)
    assert hass.states.get(entity_id).state == "Power supply 2: Module low battery"
    await notify("01 14 01 86 01 02 00", lambda s: s.state == "OK")
    assert hass.states.get(entity_id).state == "OK"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_last_problem_restored(hass: HomeAssistant, panel: FakePanel) -> None:
    """The last problem is kept across a restart even if the log no longer shows it."""
    from homeassistant.core import State
    from pytest_homeassistant_custom_component.common import mock_restore_cache

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 2},
    )
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    reg_entry = reg.async_get_or_create(
        "sensor", DOMAIN, "00:03:4f:06:00:03_last_problem", config_entry=entry,
        suggested_object_id="bentel_last_problem",
    )
    saved = {
        "text": "Zone tamper",
        "timestamp": "2026-11-30T13:22:10+01:00",
        "event_id": "0x2005",
        "class": 2,
        "restore": False,
        "zone": 3,
        "partitions": ["1"],
        "where": 0,
        "who": 2,
    }
    mock_restore_cache(
        hass, [State(reg_entry.entity_id, "Zone tamper", {**saved, "recent": [saved, "garbage"]})]
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(reg_entry.entity_id)
    assert state.state == "Zone tamper"
    assert state.attributes["class"] == 2 and len(state.attributes["recent"]) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_sms_preview_service(hass: HomeAssistant, panel: FakePanel) -> None:
    """Read-only SMS preview diagnostic (0103): raw answer returned, errors reported."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="00:03:4f:06:00:03",
        data={CONF_HOST: "127.0.0.1", CONF_PORT: panel.port, CONF_PIN: "1234"},
        options={"poll_interval": 2},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.services.has_service(DOMAIN, "sms_preview")

    result = await hass.services.async_call(
        DOMAIN, "sms_preview", {"count": 3}, blocking=True, return_response=True
    )
    answer = result[entry.entry_id]
    assert answer["supported"] is True and answer["raw"] == "00"
    assert panel.sms_requests[-1][1:] == bytes([0x00, 0x03])  # mode current, 3 SMS

    panel.sms_error = 0x01  # the panel refuses
    result = await hass.services.async_call(
        DOMAIN, "sms_preview", {}, blocking=True, return_response=True
    )
    answer = result[entry.entry_id]
    assert answer["supported"] is False and answer["code"] == 0x01
    assert not panel.errors

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not hass.services.has_service(DOMAIN, "sms_preview")
