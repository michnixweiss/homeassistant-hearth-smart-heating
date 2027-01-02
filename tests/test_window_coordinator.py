"""Coordinator behaviour around window holds."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from homeassistant.util import dt as dt_util

from custom_components.hearth.coordinator import HearthCoordinator
from custom_components.hearth.models import GlobalConfig

from .conftest import make_area

WINDOW = "binary_sensor.window"
TRV = "climate.generic"


class FakeAdapter:
    def __init__(self):
        self.target = 21.0
        self.sent = []

    def get_target_temperature(self):
        return self.target

    def is_available(self):
        return True

    async def async_set_temperature(self, temperature, **kwargs):
        self.sent.append((temperature, kwargs["change_type"]))
        self.target = temperature


def _setup():
    states = {}
    tasks = []
    hass = SimpleNamespace(
        states=SimpleNamespace(get=states.get),
        async_create_task=tasks.append,
    )
    area = make_area(climate_entities=[TRV], window_sensors=[WINDOW], min_temp=5.0)
    store = SimpleNamespace(
        areas={area.area_id: area},
        global_config=GlobalConfig(),
        schedules={},
        async_save=lambda: None,
        get_group_for_area=lambda area_id: None,
    )
    coordinator = HearthCoordinator(hass, store, None)
    adapter = FakeAdapter()
    coordinator._adapters[TRV] = adapter
    states[TRV] = SimpleNamespace(state="heat", attributes={"min_temp": 7})
    states[WINDOW] = SimpleNamespace(state="off")
    return coordinator, area, adapter, states, tasks


def test_open_lowers_and_close_restores():
    coordinator, area, adapter, states, _ = _setup()

    async def run():
        states[WINDOW].state = "on"
        await coordinator._evaluate_area(area, dt_util.now())
        states[WINDOW].state = "off"
        await coordinator._evaluate_area(area, dt_util.now())

    asyncio.run(run())
    # clamped to the device minimum, then back to the home temperature
    assert adapter.sent == [(7.0, "user"), (21.0, "schedule")]
    assert area.override is None


def test_late_hold_report_is_not_a_dial_turn():
    coordinator, area, adapter, states, tasks = _setup()

    async def run():
        states[WINDOW].state = "on"
        await coordinator._evaluate_area(area, dt_util.now())

    asyncio.run(run())
    coordinator._our_setpoints.clear()
    coordinator._handle_climate_state_change(SimpleNamespace(data={
        "entity_id": TRV,
        "old_state": SimpleNamespace(attributes={"temperature": 21.0}),
        "new_state": SimpleNamespace(attributes={"temperature": 7.0}),
    }))
    assert tasks == []


def test_each_sent_value_is_accepted_once():
    coordinator, *_ = _setup()
    coordinator._expect_echo(TRV, 17.0)
    coordinator._expect_echo(TRV, 19.0)
    assert coordinator._consume_echo(TRV, 17.0)
    assert coordinator._consume_echo(TRV, 19.0)
    assert not coordinator._consume_echo(TRV, 17.0)
