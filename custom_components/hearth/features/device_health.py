"""Device health monitoring for Danfoss Ally TRVs.

Reads diagnostic attributes from sibling HA entities (not via Zigbee reads),
detects error conditions (E10 motor stuck, etc.), and triggers automatic
re-sync (schedule push + time sync) when errors clear.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.helpers import entity_registry as er

from . import DanfossFeature

if TYPE_CHECKING:
    from ..coordinator import HearthCoordinator

_LOGGER = logging.getLogger(__name__)

# Check every 5 ticks = 5 minutes
HEALTH_CHECK_INTERVAL_TICKS = 5

HEALTHY_STATES = ("good", "nothing", "none", "ok")

# Errorname (lowercase) -> (Methode, Cooldown in Health-Checks à 5 min)
ERROR_ACTIONS = {
    "invalid_clock_information": ("_react_clock_error", 2),    # 30 min
    "low_battery": ("_react_low_battery", 288),                # 24 h
    "critical_low_battery": ("_react_critical_battery", 288),  # 24 h
}

# Diagnostics to read from sibling entities
DIAGNOSTIC_NAMES = [
    "software_error",
    "pi_heating_demand",
    "setpoint_change_source",
    "adaptation_run_status",
    "preheat_status",
    "preheat_time",
    "motor_step_counter",
    "linkquality",
]


class DeviceHealthFeature(DanfossFeature):
    """Monitor Danfoss TRV health via sibling HA entities."""

    def __init__(self, *args, coordinator: HearthCoordinator, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._coordinator = coordinator
        # entity_id -> cached diagnostics dict
        self._device_diagnostics: dict[str, dict[str, Any]] = {}
        # entity_id -> last known error string (for transition detection)
        self._previous_errors: dict[str, str | None] = {}
        # entity_id -> last known setpoint source (avoid repeated warnings)
        self._last_source: dict[str, str | None] = {}
        # (entity_id, error_name) -> remaining checks until the next reaction
        self._error_reaction_cooldown: dict[tuple[str, str], int] = {}

    async def async_tick(self, now: datetime, tick_count: int) -> None:
        if tick_count % HEALTH_CHECK_INTERVAL_TICKS != 0:
            return

        for area in self.store.areas.values():
            if not area.enabled:
                continue
            for entity_id in self._get_danfoss_entities(area):
                try:
                    await self._check_device(entity_id, now)
                except Exception:
                    _LOGGER.exception("Health check failed for %s", entity_id)

    async def _check_device(self, entity_id: str, now: datetime) -> None:
        diag: dict[str, Any] = {}

        # Read all diagnostic values from sibling entities
        for name in DIAGNOSTIC_NAMES:
            val = self._read_sibling_state(entity_id, name)
            diag[name] = val

        # Parse numeric values
        for name in ("pi_heating_demand", "motor_step_counter", "linkquality"):
            raw = diag.get(name)
            if raw is not None:
                try:
                    diag[name] = int(float(raw))
                except (ValueError, TypeError):
                    pass

        # Derive error state.
        # ZHA reports "nothing" for no error, Z2M reports "Good".
        sw_error = diag.get("software_error")
        # State is just nothing/something; errornames are listed in attributes.
        has_error = (
            sw_error is not None
            and sw_error.lower() not in HEALTHY_STATES
        )
        active: list[str] = []
        if has_error:
            attrs = self._read_software_error_attributes(entity_id)
            active = self._active_errors(attrs)
            if not active:
                # Z2M lists the error names in the state, comma separated
                active = [
                    name.strip() for name in sw_error.split(",")
                    if name.strip().lower() in ERROR_ACTIONS
                ]
            _LOGGER.debug(
                "Health %s: state=%s attrs=%s active=%s",
                entity_id, sw_error, attrs, active,
            )
        error_text = ", ".join(active) if active else (sw_error if has_error else None)
        diag["has_error"] = has_error
        diag["active_errors"] = active
        diag["error_code"] = error_text

        self._device_diagnostics[entity_id] = diag

        # Detect error transitions
        prev_error = self._previous_errors.get(entity_id)
        if has_error and prev_error != error_text:
            # New error detected
            self._log_command(
                entity_id, "health_error", False,
                f"Error detected: {error_text}",
            )
            _LOGGER.warning("Danfoss error on %s: %s", entity_id, error_text)
        elif not has_error and prev_error:
            # Error cleared - trigger re-sync
            self._log_command(
                entity_id, "health_recovery", True,
                f"Error cleared (was: {prev_error}), triggering re-sync",
            )
            _LOGGER.info("Danfoss error cleared on %s (was: %s)", entity_id, prev_error)
            names = [n.strip().lower() for n in prev_error.split(",")]
            no_resync = {"invalid_clock_information"}
            if not all(n in no_resync for n in names):
                await self._coordinator.async_on_device_error_recovery(entity_id)

        # reaction of active error (with cooldown)
        active_lower = [a.lower() for a in active]
        for key in list(self._error_reaction_cooldown):
            if key[0] == entity_id and key[1] not in active_lower:
                del self._error_reaction_cooldown[key]
        for name in active:
            entry = ERROR_ACTIONS.get(name.lower())
            if not entry:
                continue
            action, cooldown = entry
            key = (entity_id, name.lower())
            left = self._error_reaction_cooldown.get(key, 0)
            if left > 0:
                self._error_reaction_cooldown[key] = left - 1
                continue
            self._error_reaction_cooldown[key] = cooldown
            self._log_command(entity_id, "health_reaction", True, f"{name}: {action}")
            try:
                await getattr(self, action)(entity_id)
            except Exception:
                _LOGGER.exception("Reaction %s failed for %s", action, entity_id)
 
        self._previous_errors[entity_id] = error_text if has_error else None

        # Detect setpoint source changes.
        # "External" / "Externally" = our integration (good)
        # "Schedule" = on-device pushed schedule (also good, we pushed it)
        # "Manual" = user turned the TRV dial (flag it)
        source = diag.get("setpoint_change_source")
        prev_source = self._last_source.get(entity_id)
        expected_sources = ("External", "Externally", "Schedule")
        if source and source not in expected_sources and source != prev_source:
            self._log_command(
                entity_id, "health_source_change", False,
                f"Setpoint changed by '{source}' (manual intervention)",
            )
            _LOGGER.warning(
                "Setpoint on %s changed by '%s' (manual intervention)",
                entity_id, source,
            )
        self._last_source[entity_id] = source

    def _read_software_error_attributes(self, entity_id: str) -> dict[str, Any]:
        """Return attributes of the sibling *_software_error entity."""
        sibling_eid = self._build_sibling_cache(entity_id).get("software_error")
        if sibling_eid is None:
            return {}
        st = self.hass.states.get(sibling_eid)
        return dict(st.attributes) if st else {}

    @staticmethod
    def _active_errors(attrs: dict[str, Any]) -> list[str]:
        """Names of all attributes that are True (friendly_name etc. ignored)."""
        return sorted(
            key for key, val in attrs.items()
            if val is True or (isinstance(val, str) and val.lower() == "true")
        )

    async def _react_clock_error(self, entity_id: str) -> None:
        _LOGGER.warning(
            "Clock error on %s: triggering time sync + schedule push", entity_id
        )
        await self._coordinator.async_resync_device(entity_id, "clock error")

    async def _react_low_battery(self, entity_id: str) -> None:
        self.hass.bus.async_fire(
            "hearth_device_error",
            {"entity_id": entity_id, "error": "low_battery"},
        )

    async def _react_critical_battery(self, entity_id: str) -> None:
        self.hass.bus.async_fire(
            "hearth_device_error",
            {"entity_id": entity_id, "error": "critical_low_battery"},
        )

    def get_device_diagnostics(self, entity_id: str) -> dict[str, Any] | None:
        """Return cached diagnostics for a device."""
        return self._device_diagnostics.get(entity_id)

    def get_all_diagnostics(self) -> dict[str, dict[str, Any]]:
        """Return all cached diagnostics."""
        return dict(self._device_diagnostics)
