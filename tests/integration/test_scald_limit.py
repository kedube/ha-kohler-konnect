"""Max Temperature (the scald limit) on every path that sends the valve a word.

The limit is a setting each outlet record holds. A zone is held to the lowest of its
outlets' limits; a word that would open water above it is capped where Home Assistant
built it from the valve's own report, and refused where it came from somewhere else (a
stored preset, a typed word). A stop is never refused.
"""

from __future__ import annotations

import copy

import pytest
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import SERVICE_TURN_OFF, SERVICE_TURN_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.kohler_konnect.konnect.valve_hex import (
    command_form,
    decode_word,
    encode_word,
    with_temperature_tenths,
)

from .conftest import account

# `quick_usage_reads` and `us_units` are autouse fixtures, imported to apply here too.
from .test_shower_entities import (  # noqa: F401
    CONTROL_PRESET,
    FAVORITE,
    MAX_TEMPERATURE,
    PRESETS,
    SHOWER_ON,
    SHOWERHEAD,
    SOLO,
    TEMPERATURE,
    ShowerKohler,
    call,
    choose,
    custom_shower,
    quick_usage_reads,
    send_valve_hex,
    set_number,
    setup,
    solo,
    state,
    us_units,
    word,
)

# Preset words: byte 0 carries outlet 1 as 0x04 and the temperature's high bit as 0x01.
# 0x1CC is 46.0 °C (115 °F), above the 43.3 °C (110 °F) limit these tests set.
HOT_PRESET_WORDS = [
    {"valveIndex": "Valve1", "hexString": "05CC9C"},
    {"valveIndex": "Valve2", "hexString": "000000"},
]


@pytest.fixture
def kohler(aioclient_mock: AiohttpClientMocker) -> ShowerKohler:
    return ShowerKohler(aioclient_mock)


def scald_limit(kohler: ShowerKohler, celsius: float, outlets=range(3)) -> None:
    """Set ``maximumOutletTemperature`` on each outlet, as `gcsadvancestate` reports it."""
    for outlet in outlets:
        fields = kohler.outlet_fields.setdefault(outlet, {})
        fields["maximumOutletTemperature"] = str(celsius)
        # The valve keeps Default Temperature at or below the limit.
        fields["defaultOutletTemperature"] = str(min(celsius, 38.8))


async def test_shower_on_refuses_a_default_shower_above_max_temperature(
    hass: HomeAssistant, config_entry: MockConfigEntry, kohler: ShowerKohler
) -> None:
    """Preset 1 keeps the temperature it was saved with; the limit can be lower now."""
    presets = copy.deepcopy(PRESETS[:1])
    presets[0]["valveDetails"] = HOT_PRESET_WORDS
    kohler.gcs_presets = presets
    scald_limit(kohler, 43.3)
    await setup(hass, config_entry)

    with pytest.raises(HomeAssistantError, match=r"above its Max Temperature of 43\.3"):
        await call(hass, SWITCH_DOMAIN, SERVICE_TURN_ON, SHOWER_ON)
    assert kohler.sent(SOLO) == []


async def test_a_favorite_above_max_temperature_is_not_started(
    hass: HomeAssistant, config_entry: MockConfigEntry, kohler: ShowerKohler
) -> None:
    presets = copy.deepcopy(PRESETS)
    evening = next(p for p in presets if p["title"] == "Evening")
    evening["valveDetails"] = HOT_PRESET_WORDS
    kohler.gcs_presets = presets
    scald_limit(kohler, 43.3)
    await setup(hass, config_entry)

    with pytest.raises(HomeAssistantError, match="above its Max Temperature"):
        await choose(hass, FAVORITE, "Evening")
    assert kohler.sent(CONTROL_PRESET) == []
    # A favorite within the limit still starts.
    await choose(hass, FAVORITE, "Morning")
    assert [b["preset"] for b in kohler.sent(CONTROL_PRESET)] == ["2"]


async def test_an_outlet_change_holds_a_running_setpoint_to_the_limit(
    hass: HomeAssistant, config_entry: MockConfigEntry, kohler: ShowerKohler
) -> None:
    """Max Temperature lowered mid-shower: opening another outlet sends the new limit."""
    scald_limit(kohler, 40.0)
    await setup(hass, config_entry)
    await solo(hass, word(0b001, celsius=45.0))

    await call(hass, SWITCH_DOMAIN, SERVICE_TURN_ON, SHOWERHEAD)

    (sent,) = kohler.words()
    assert sent[0].outlet_mask == 0b011
    assert sent[0].temperature_celsius == 40.0


async def test_a_fractional_fahrenheit_setpoint_stays_within_the_limit(
    hass: HomeAssistant, config_entry: MockConfigEntry, kohler: ShowerKohler
) -> None:
    """117.95 °F is 47.75 °C, which rounds above a 47.7 °C limit as a whole tenth."""
    await setup(hass, config_entry)
    await solo(hass, word(0b001))

    await set_number(hass, TEMPERATURE, 117.95)

    assert round(kohler.words()[-1][0].temperature_celsius * 10) == 477


async def test_the_lowest_outlet_limit_governs_the_zone(
    hass: HomeAssistant, config_entry: MockConfigEntry, kohler: ShowerKohler
) -> None:
    """Outlets left apart by a write that failed part-way hold the zone to the lowest."""
    scald_limit(kohler, 40.0, outlets=[2])
    await setup(hass, config_entry)
    await solo(hass, word(0))
    valve = account(hass, config_entry).valves[0]
    assert valve.scald_limit_tenths(1) == 400

    with pytest.raises(ServiceValidationError, match=r"Max Temperature of 40\.0"):
        await send_valve_hex(hass, zone1_hex=encode_word(0x01, 45.0, 100.0, 0b001))
    assert kohler.sent(SOLO) == []
    assert float(state(hass, TEMPERATURE).attributes["max"]) == 104
    # Max Temperature shows the limit every write keeps to.
    assert float(state(hass, MAX_TEMPERATURE).state) == 104


async def test_a_stop_is_never_refused_for_its_temperature(
    hass: HomeAssistant, config_entry: MockConfigEntry, kohler: ShowerKohler
) -> None:
    """A word that opens nothing runs no water, whatever temperature it carries."""
    scald_limit(kohler, 40.0)
    await setup(hass, config_entry)
    await solo(hass, word(0b001, celsius=45.0))

    await send_valve_hex(hass, zone1_hex=encode_word(0x01, 45.0, 100.0, 0))
    await call(hass, SWITCH_DOMAIN, SERVICE_TURN_OFF, SHOWER_ON)

    assert [pair[0].outlet_mask for pair in kohler.words()] == [0, 0]


async def test_custom_shower_keeps_to_each_zones_minimum_flow(
    hass: HomeAssistant, config_entry: MockConfigEntry, kohler: ShowerKohler
) -> None:
    """The flow sent becomes the zone's Flow, so it keeps to the Flow control's range."""
    for outlet in range(3):
        kohler.outlet_fields.setdefault(outlet, {})["minimumFlowrate"] = "40"  # 80 %
    await setup(hass, config_entry)

    with pytest.raises(
        ServiceValidationError, match="below this valve's minimum of 80"
    ):
        await custom_shower(hass, zone1_temperature=100, zone1_outlet_1=True, flow=8)
    assert kohler.sent(SOLO) == []
    await custom_shower(hass, zone1_temperature=100, zone1_outlet_1=True, flow=80)
    assert kohler.words()[-1][0].flow_percent == 80


async def test_an_all_zero_status_word_for_zone_2_is_treated_as_blank(
    hass: HomeAssistant, config_entry: MockConfigEntry, kohler: ShowerKohler
) -> None:
    """Its command half is the sentinel, which would make the valve drop zone 1 too."""
    kohler.valve_outlets = (3, 3)
    await setup(hass, config_entry)
    await solo(hass, word(0b001), word(0, zone=2))

    response = await send_valve_hex(
        hass, zone1_hex="0184C800", zone2_hex="0000000000000001"
    )

    assert response["zone2_hex"] != "00000000"
    body = kohler.sent(SOLO)[-1]["gcsValveControlModel"]
    assert body["secondaryValve1"] != "00000000"


async def test_send_valve_hex_drops_status_bits_copied_from_a_report(
    hass: HomeAssistant, config_entry: MockConfigEntry, kohler: ShowerKohler
) -> None:
    """At temperature (0x04) and at flow (0x08) are read-only; a command never sets them."""
    await setup(hass, config_entry)

    response = await send_valve_hex(hass, zone1_hex="0D84C801")

    assert response["zone1_hex"] == "0184C801"


def test_with_temperature_tenths_changes_only_the_setpoint() -> None:
    for word_in in ("41C2C843", "1190C8C1", "01FFC800"):
        changed = with_temperature_tenths(word_in, 400)
        before, after = decode_word(word_in), decode_word(changed)
        assert after.temperature_celsius == 40.0
        assert (after.prefix & 0xFC, after.flow_percent, after.outlet_mask) == (
            before.prefix & 0xFC,
            before.flow_percent,
            before.outlet_mask,
        )
        assert changed[6:8] == word_in[6:8]


def test_command_form_clears_only_the_status_bits() -> None:
    assert command_form("0D84C8C1") == "0184C8C1"
    assert command_form("1184c801") == "1184C801"
