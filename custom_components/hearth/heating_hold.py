"""Heating holds: temporary reasons why an area must not heat.

A hold does not change what an area *wants* (schedule, override, home/away).
It only changes what is delivered to the TRVs, so lifting the last hold brings
the area back to whatever is wanted at that moment.

This is the rule for *all* TRVs. The only reason today is an open window;
further reasons only need to be added to ``reasons()``.

Delivery per TRV:

- DELIVERY_FLAG: Danfoss Ally with uncovered radiator. Only External Open
  Window Detected (0x4003) is written, see features/window_coordination.py.
- DELIVERY_SETPOINT: covered Danfoss Ally (ignores 0x4003) and generic TRVs
  are lowered to the minimum setpoint by the coordinator.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .adapters.danfoss_ally import DanfossAllyAdapter

if TYPE_CHECKING:
    from .coordinator import HearthCoordinator
    from .models import AreaConfig

HOLD_WINDOW = "window"

DELIVERY_FLAG = "flag"
DELIVERY_SETPOINT = "setpoint"


class HeatingHolds:
    """Decide whether an area is held and how each TRV gets to know it."""

    def __init__(self, coordinator: HearthCoordinator) -> None:
        self._coordinator = coordinator
        # area_id -> any window open at the last evaluation
        self._window_open: dict[str, bool] = {}

    def reasons(self, area: AreaConfig) -> list[str]:
        """Active hold reasons for an area. Disabled areas have none."""
        if not area.enabled:
            return []
        reasons = []
        if self.is_window_open(area):
            reasons.append(HOLD_WINDOW)
        return reasons

    def is_window_open(self, area: AreaConfig) -> bool:
        for sensor_id in area.window_sensors or []:
            state = self._coordinator.hass.states.get(sensor_id)
            if state and state.state == "on":
                return True
        return False

    def window_changed(self, area: AreaConfig) -> bool:
        """Remember the window state, True if it differs from the last call."""
        is_open = self.is_window_open(area)
        previous = self._window_open.get(area.area_id)
        self._window_open[area.area_id] = is_open
        return previous is not None and previous != is_open

    def delivery(self, area: AreaConfig, entity_id: str) -> str | None:
        """How a TRV is held right now, None if it is not held."""
        if not self.reasons(area):
            return None
        adapter = self._coordinator._adapters.get(entity_id)
        if (
            entity_id not in area.covered_entities
            and isinstance(adapter, DanfossAllyAdapter)
            and adapter.backend is not None
            and adapter.backend.get_device_ieee(entity_id)
        ):
            return DELIVERY_FLAG
        return DELIVERY_SETPOINT
