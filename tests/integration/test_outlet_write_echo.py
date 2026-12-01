"""An outlet announcement landing while an outlet write's POSTs are still going out.

The write's value is unconfirmed from its first POST on, so a late echo of what it
replaced is held to the same rule mid-chain as after it: it must not put the old value
back into the cache that the next outlet write echoes.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from .conftest import VALVE_ID, FakeMqttClient
from .test_review3_valve import GetHeldKohler, _announce, _sent
from .test_review_writes import quick_usage_reads, us_units, valve_of  # noqa: F401
from .test_shower_entities import WRITE_OUTLET, setup


class OutletPostHeld(GetHeldKohler):
    """Holds the ``hold_nth`` `writeoutletconfig` POST until ``release`` is set."""

    def __init__(self, mocker: AiohttpClientMocker) -> None:
        super().__init__(mocker)
        self.hold_nth: int | None = None
        self.count = 0
        self.release = asyncio.Event()
        self.reached = asyncio.Event()

    async def _api(self, method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        if (
            self.hold_nth
            and method.lower() == "post"
            and url.path.endswith(WRITE_OUTLET)
        ):
            self.count += 1
            if self.count == self.hold_nth:
                self.reached.set()
                await self.release.wait()
        return await super()._api(method, url, data)


@pytest.fixture
def kohler(aioclient_mock: AiohttpClientMocker) -> OutletPostHeld:
    return OutletPostHeld(aioclient_mock)


async def _write_with_echo_mid_chain(
    hass: HomeAssistant,
    kohler: OutletPostHeld,
    valve: Any,
    echo: dict[str, str],
    **write,
) -> None:
    """Write ``write``, announcing ``echo`` for outlet 0 while outlet 1's POST is held."""
    kohler.hold_nth, kohler.count = 2, 0
    task = asyncio.ensure_future(valve.async_write_outlet_setting(**write))
    await asyncio.wait_for(kohler.reached.wait(), 5)
    FakeMqttClient.instances[-1].deliver(
        {
            "sku": "GCS",
            "deviceid": VALVE_ID,
            "data": {
                "code": "READ_GCS_OUTLET_CONFIG_CFG",
                "attributes": [_announce(0, **echo)],
            },
        }
    )
    for _ in range(20):
        await asyncio.sleep(0)
    kohler.release.set()
    kohler.hold_nth = None
    await task
    _cancel_checks(valve)
    await hass.async_block_till_done()


def _cancel_checks(valve: Any) -> None:
    for task in list(valve._verify_tasks.values()):
        task.cancel()


@pytest.mark.parametrize("first", [None, 450])
async def test_an_echo_mid_chain_does_not_restore_the_old_scald_limit(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    kohler: OutletPostHeld,
    first: int | None,
) -> None:
    kohler.outlet_fields = {i: {"maximumOutletTemperature": "47.7"} for i in range(3)}
    await setup(hass, config_entry)
    valve = valve_of(hass, config_entry)
    echo = "477"
    if first is not None:
        # A first change whose check is not yet due, then a second seconds later.
        await valve.async_write_outlet_setting(maximum_temperature_tenths=first)
        _cancel_checks(valve)
        await hass.async_block_till_done()
        echo = str(first)

    await _write_with_echo_mid_chain(
        hass,
        kohler,
        valve,
        {"maximumOutletTemperature": echo},
        maximum_temperature_tenths=400,
    )

    assert valve.gcs_state.outlet_limits[0].maximum_temperature_tenths == 400
    kohler.posts.clear()
    # Another setting inside the catch-up window: no check read, so the cache is sent.
    await valve.async_write_outlet_setting(maximum_run_time=2700)
    assert _sent(kohler, "maximumOutletTemperature") == ["400"] * 3


async def test_an_echo_of_the_other_setting_mid_chain_keeps_the_new_limit(
    hass: HomeAssistant, config_entry: MockConfigEntry, kohler: OutletPostHeld
) -> None:
    """Default lowered first, as the refusal message says, then Max seconds later."""
    kohler.outlet_fields = {
        i: {"maximumOutletTemperature": "47.7", "defaultOutletTemperature": "40.0"}
        for i in range(3)
    }
    await setup(hass, config_entry)
    valve = valve_of(hass, config_entry)
    await valve.async_write_outlet_setting(default_temperature_tenths=350)
    _cancel_checks(valve)
    await hass.async_block_till_done()

    await _write_with_echo_mid_chain(
        hass,
        kohler,
        valve,
        {"maximumOutletTemperature": "477", "defaultOutletTemperature": "350"},
        maximum_temperature_tenths=380,
    )

    kohler.posts.clear()
    await valve.async_write_outlet_setting(maximum_run_time=2700)
    assert _sent(kohler, "maximumOutletTemperature") == ["380"] * 3


async def test_a_write_that_reached_no_outlet_leaves_nothing_unconfirmed(
    hass: HomeAssistant, config_entry: MockConfigEntry, kohler: OutletPostHeld
) -> None:
    await setup(hass, config_entry)
    valve = valve_of(hass, config_entry)
    kohler.fail_api(WRITE_OUTLET, (500, {"error": "boom"}))

    with pytest.raises(HomeAssistantError, match="failed at the first outlet"):
        await valve.async_write_outlet_setting(maximum_temperature_tenths=400)

    assert valve._outlet_unconfirmed == {}
