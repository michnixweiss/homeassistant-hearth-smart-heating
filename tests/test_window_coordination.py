"""Tests for heating holds and the Danfoss window flag."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from custom_components.hearth.adapters.danfoss_ally import DanfossAllyAdapter
from custom_components.hearth.adapters.generic_climate import GenericClimateAdapter
from custom_components.hearth.adapters.zigbee.z2m_backend import Z2MBackend
from custom_components.hearth.adapters.zigbee.zha_backend import ZHABackend
from custom_components.hearth.features.window_coordination import (
    WindowCoordinationFeature,
)
from custom_components.hearth.heating_hold import (
    DELIVERY_FLAG,
    DELIVERY_SETPOINT,
    HeatingHolds,
)

from .conftest import make_area

T0 = datetime(2027, 1, 4, 12, 0, tzinfo=timezone.utc)
WINDOW = "binary_sensor.window"
TRV = "climate.danfoss"


class Setup:
    def __init__(self, backend_cls=ZHABackend, covered=()):
        self.states = {}
        self.writes = []
        self.switch = None  # readback value, None = no switch entity
        self.fail = False
        hass = SimpleNamespace(states=SimpleNamespace(get=self.states.get))
        self.area = make_area(
            climate_entities=[TRV, "climate.generic"],
            window_sensors=[WINDOW],
            covered_entities=list(covered),
        )
        danfoss = DanfossAllyAdapter.__new__(DanfossAllyAdapter)
        danfoss.hass, danfoss.entity_id = hass, TRV
        backend = backend_cls(hass)
        backend.get_device_ieee = lambda entity_id: "id"

        async def write(entity_id, cluster, attr, value, manufacturer=None):
            self.writes.append(value)
            if self.fail:
                raise RuntimeError("zigbee down")

        backend.async_write_attribute = write
        danfoss._backend = backend
        adapters = {
            TRV: danfoss,
            "climate.generic": GenericClimateAdapter(hass, "climate.generic"),
        }
        coordinator = SimpleNamespace(hass=hass, _adapters=adapters)
        coordinator.holds = self.holds = HeatingHolds(coordinator)
        store = SimpleNamespace(areas={self.area.area_id: self.area})
        self.feature = WindowCoordinationFeature(
            hass, store, adapters, {}, coordinator=coordinator
        )
        self.feature._read_sibling_state = lambda entity_id, name: self.switch
        for entity_id in self.area.climate_entities:
            self.states[entity_id] = SimpleNamespace(state="heat", attributes={})
        self.window(False)

    def window(self, is_open):
        self.states[WINDOW] = SimpleNamespace(state="on" if is_open else "off")

    def sync(self, minutes=0):
        asyncio.run(
            self.feature.async_sync_area(self.area, T0 + timedelta(minutes=minutes))
        )


def test_delivery_per_trv():
    s = Setup()
    assert s.holds.delivery(s.area, TRV) is None
    s.window(True)
    assert s.holds.delivery(s.area, TRV) == DELIVERY_FLAG
    assert s.holds.delivery(s.area, "climate.generic") == DELIVERY_SETPOINT
    s.area.covered_entities = [TRV]
    assert s.holds.delivery(s.area, TRV) == DELIVERY_SETPOINT


def test_flag_follows_window_without_expiry():
    s = Setup()
    s.window(True)
    for minute in range(0, 120):
        s.sync(minute)
    assert s.writes == [1]
    assert s.holds.delivery(s.area, TRV) == DELIVERY_FLAG
    s.window(False)
    s.sync(120)
    assert s.writes == [1, 0]


def test_z2m_gets_booleans():
    s = Setup(backend_cls=Z2MBackend)
    s.window(True)
    s.sync()
    assert s.writes == [True] and isinstance(s.writes[0], bool)


def test_unconfirmed_switch_is_retried_with_backoff():
    s = Setup()
    s.window(True)
    s.switch = "off"  # ZHA fell back
    written_at = []
    for minute in range(0, 61):
        before = len(s.writes)
        s.sync(minute)
        if len(s.writes) > before:
            written_at.append(minute)
    assert written_at == [0, 1, 3, 7, 15, 30, 45, 60]


def test_failed_write_keeps_retrying_until_confirmed():
    s = Setup()
    s.window(True)
    s.fail = True
    s.sync()
    s.fail = False
    s.sync(1)
    s.switch = "on"
    for minute in range(2, 40):
        s.sync(minute)
    assert s.writes == [1, 1]


def test_covered_trv_never_gets_the_flag():
    s = Setup(covered=[TRV])
    s.window(True)
    s.sync()
    assert 1 not in s.writes


def test_late_fallback_continues_the_backoff():
    s = Setup()
    s.window(True)
    s.switch = "on"  # still shows the new value at the first check
    s.sync(0)
    s.sync(1)
    s.switch = "off"
    written_at = []
    for minute in range(2, 16):
        before = len(s.writes)
        s.sync(minute)
        if len(s.writes) > before:
            written_at.append(minute)
    assert written_at == [2, 4, 8]
