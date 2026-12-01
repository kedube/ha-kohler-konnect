"""Tests for following dispenses, from commands and the instant-updates feed."""

from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.kohler_konnect.const import (
    DISPENSE_MAX,
    DOMAIN,
    FAUCET_CONFIG_REFRESH_INTERVAL,
    FAUCET_SCAN_INTERVAL_ACTIVE,
    FAUCET_SCAN_INTERVAL_PUSH_ACTIVE,
)
from custom_components.kohler_konnect.faucet.coordinator import dispense_limit
from custom_components.kohler_konnect.konnect.faucet import FaucetEvent, parse_event

from .conftest import (
    FakeKohler,
    FakeMqttClient,
    feed_message,
    preset_message,
    to_envelope,
    water_message,
)

DISPENSING = "binary_sensor.kitchen_dispensing"
CUP = "button.kitchen_dispense_250_ml"


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _press(hass: HomeAssistant, entity_id: str) -> None:
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )


async def _deliver(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, message: dict
) -> None:
    FakeMqttClient.instances[-1].deliver(message)
    await _advance(hass, freezer, timedelta(seconds=1))  # refresh cooldown


def _event(message: dict) -> FaucetEvent | None:
    return parse_event(to_envelope(message))


def test_parse_event() -> None:
    assert _event(water_message("On")) == FaucetEvent(status="On", handle="OPEN")
    assert _event(preset_message("Tea", "ON")) == FaucetEvent(
        preset="Tea", preset_id="exp-1", preset_on=True
    )
    assert _event(preset_message("Tea", "OFF")) == FaucetEvent(
        preset="Tea", preset_id="exp-1", preset_on=False
    )
    # Like the app, anything but "OFF" means the preset is running.
    assert _event(preset_message("Tea", "Started")).preset_on is True
    assert _event(feed_message("SENSATE_LEAK_DETECTED_ALT")) == FaucetEvent(leak=True)
    # The app checks only the code of a leak alert.
    assert _event({"data": {"code": "SENSATE_LEAK_DETECTED_ALT"}}) == FaucetEvent(
        leak=True
    )
    assert _event(
        feed_message("INSTALL_FIRMWARE_STS", status="Installed", version="17.0")
    ) == FaucetEvent(firmware="Installed")
    assert _event(feed_message("FirmwareUpdate", version="17.0")) is None
    assert _event({"data": {"attributes": "junk"}}) is None


async def test_dispense_without_the_feed(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    kohler: FakeKohler,
) -> None:
    await _press(hass, CUP)
    # The re-read right after the command still says "Off": too soon to tell.
    assert hass.states.get(DISPENSING).state == "on"

    kohler.state["status"] = "On"
    await _advance(hass, freezer, FAUCET_SCAN_INTERVAL_ACTIVE)
    assert hass.states.get(DISPENSING).state == "on"

    kohler.state["status"] = "Off"
    await _advance(hass, freezer, FAUCET_SCAN_INTERVAL_ACTIVE)
    assert hass.states.get(DISPENSING).state == "off"


async def test_short_dispense_between_polls(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    kohler: FakeKohler,
) -> None:
    """A quarter cup runs for about a second; no poll ever sees the water on.

    A poll's "Off" can be from before the command, since the faucet's state lags one by
    tens of seconds (`docs/protocol/sensate_faucet.md` §2.2). So the dispense ends with
    the first poll a minute after the press, when the cloud has caught up.
    """
    await _press(hass, CUP)
    for _ in range(11):  # to 55 s after the press
        await _advance(hass, freezer, FAUCET_SCAN_INTERVAL_ACTIVE)
        assert hass.states.get(DISPENSING).state == "on"
    await _advance(hass, freezer, FAUCET_SCAN_INTERVAL_ACTIVE)
    assert hass.states.get(DISPENSING).state == "off"


async def test_a_dispense_outlasts_the_faucet_state_s_lag(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    kohler: FakeKohler,
) -> None:
    """Without the stream, two litres were over at the first poll, five seconds in, while
    the faucet's state still said "Off" from before the command and the water ran on."""
    await hass.services.async_call(
        DOMAIN, "dispense", {"amount": 2, "unit": "l"}, blocking=True
    )
    for _ in range(3):  # 5 to 15 s in, the state still from before the command
        await _advance(hass, freezer, FAUCET_SCAN_INTERVAL_ACTIVE)
        assert hass.states.get(DISPENSING).state == "on"

    kohler.state["status"] = "On"
    await _advance(hass, freezer, FAUCET_SCAN_INTERVAL_ACTIVE)
    assert hass.states.get(DISPENSING).state == "on"
    # Seen running, the next poll that says "Off" ends it at once.
    kohler.state["status"] = "Off"
    await _advance(hass, freezer, FAUCET_SCAN_INTERVAL_ACTIVE)
    assert hass.states.get(DISPENSING).state == "off"


async def test_dispense_with_the_feed(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    push_entry: MockConfigEntry,
    kohler: FakeKohler,
) -> None:
    await _press(hass, CUP)
    await _deliver(hass, freezer, water_message("On"))
    # A poll that lags the feed doesn't end it.
    await _advance(hass, freezer, FAUCET_SCAN_INTERVAL_PUSH_ACTIVE)
    assert hass.states.get(DISPENSING).state == "on"

    await _deliver(hass, freezer, water_message("Off"))
    assert hass.states.get(DISPENSING).state == "off"


async def test_preset_from_the_app(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    push_entry: MockConfigEntry,
    kohler: FakeKohler,
) -> None:
    await _deliver(hass, freezer, preset_message("A Glass of Water", "ON"))
    state = hass.states.get(DISPENSING)
    assert state.state == "on"
    assert state.attributes["preset"] == "A Glass of Water"

    await _deliver(hass, freezer, preset_message("A Glass of Water", "OFF"))
    state = hass.states.get(DISPENSING)
    assert state.state == "off"
    assert "preset" not in state.attributes


async def test_preset_ends_when_the_water_stops(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    push_entry: MockConfigEntry,
    kohler: FakeKohler,
) -> None:
    await _deliver(hass, freezer, preset_message("One Cup", "ON"))
    await _deliver(hass, freezer, water_message("On"))
    await _deliver(hass, freezer, water_message("Off"))
    assert hass.states.get(DISPENSING).state == "off"


async def test_gives_up_if_the_end_never_arrives(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    push_entry: MockConfigEntry,
    kohler: FakeKohler,
) -> None:
    kohler.presets = [
        {"experienceId": "exp-1", "title": "One Cup", "dispenseAmount": 0.236588}
    ]
    await _advance(hass, freezer, FAUCET_CONFIG_REFRESH_INTERVAL)
    await _deliver(hass, freezer, preset_message("One Cup", "ON"))
    await _advance(hass, freezer, DISPENSE_MAX - timedelta(seconds=5))
    assert hass.states.get(DISPENSING).state == "on"
    # Not left on until the next poll, minutes later: a second past the limit.
    await _advance(hass, freezer, timedelta(seconds=6))
    assert hass.states.get(DISPENSING).state == "off"


async def test_unknown_preset_allows_for_the_largest_amount(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    push_entry: MockConfigEntry,
    kohler: FakeKohler,
) -> None:
    """A preset the integration hasn't read yet may be up to 3 gallons."""
    limit = timedelta(seconds=dispense_limit(None))
    assert limit > DISPENSE_MAX
    await _deliver(hass, freezer, preset_message("New Preset", "ON"))
    await _advance(hass, freezer, limit - timedelta(seconds=5))
    assert hass.states.get(DISPENSING).state == "on"
    await _advance(hass, freezer, timedelta(seconds=6))
    assert hass.states.get(DISPENSING).state == "off"


async def test_large_dispense_lasts_longer(
    freezer: FrozenDateTimeFactory,
    hass: HomeAssistant,
    push_entry: MockConfigEntry,
    kohler: FakeKohler,
) -> None:
    """Ten liters take longer than two minutes, even at full flow."""
    await hass.services.async_call(
        DOMAIN, "dispense", {"amount": 10, "unit": "l"}, blocking=True
    )
    await _deliver(hass, freezer, water_message("On"))
    await _advance(hass, freezer, DISPENSE_MAX + timedelta(seconds=30))
    assert hass.states.get(DISPENSING).state == "on"
    await _advance(
        hass, freezer, timedelta(seconds=dispense_limit(10) + 1) - DISPENSE_MAX
    )
    assert hass.states.get(DISPENSING).state == "off"
