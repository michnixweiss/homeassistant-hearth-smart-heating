"""Write External Open Window Detected (0x4003) to uncovered Danfoss TRVs.

Whether a TRV should carry the flag is decided in heating_hold.py. This module
only gets the value onto the device:

- write immediately when the wanted value changes
- check the result no earlier than one minute later: under ZHA the 0x4003
  switch first shows the new value and falls back if the TRV never confirms
- retry after 1, 2, 4, 8 and then every 15 minutes, warn from the third retry
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from ..adapters.zigbee.z2m_backend import Z2MBackend
from ..danfoss_const import (
    ATTR_EXTERNAL_OPEN_WINDOW_DETECTED,
    CLUSTER_THERMOSTAT,
    DANFOSS_MFR_CODE,
)
from ..heating_hold import DELIVERY_FLAG
from . import DanfossFeature

if TYPE_CHECKING:
    from ..coordinator import HearthCoordinator
    from ..models import AreaConfig

_LOGGER = logging.getLogger(__name__)

RETRY_DELAYS_MIN = (1, 2, 4, 8)
RETRY_DELAY_MAX_MIN = 15
WARN_FROM_RETRY = 3
# Ticks are not exactly 60 s apart
TICK_JITTER = timedelta(seconds=5)


@dataclass
class _FlagWrite:
    wanted: bool
    attempts: int = 0
    next_check: datetime | None = None
    sent: bool = False  # last write raised no error


class WindowCoordinationFeature(DanfossFeature):
    """Keep the external window flag of Danfoss TRVs up to date."""

    def __init__(self, *args, coordinator: HearthCoordinator, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._coordinator = coordinator
        self._writes: dict[str, _FlagWrite] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def async_tick(self, now: datetime, tick_count: int) -> None:
        for area in list(self.store.areas.values()):
            await self.async_sync_area(area, now)

    async def async_sync_area(self, area: AreaConfig, now: datetime) -> None:
        for entity_id in self._get_danfoss_entities(area):
            wanted = (
                self._coordinator.holds.delivery(area, entity_id) == DELIVERY_FLAG
            )
            # Without window sensors leave a TRV alone that we never touched
            if not wanted and entity_id not in self._writes and not area.window_sensors:
                continue
            async with self._locks.setdefault(entity_id, asyncio.Lock()):
                await self._async_sync_entity(entity_id, wanted, now)

    async def async_release(self, entity_ids: list[str]) -> None:
        """Clear the flag of TRVs that leave Hearth's control (one attempt)."""
        for entity_id in entity_ids:
            write = self._writes.pop(entity_id, None)
            if write and write.wanted:
                await self._async_write(entity_id, False)

    async def _async_sync_entity(
        self, entity_id: str, wanted: bool, now: datetime
    ) -> None:
        write = self._writes.get(entity_id)
        if write is None or write.wanted != wanted:
            write = self._writes[entity_id] = _FlagWrite(wanted)
        elif write.next_check and now < write.next_check:
            return
        else:
            actual = self._read_sibling_state(entity_id, "window_open_external")
            # Without a readable switch a write without error has to do
            if actual == ("on" if wanted else "off") or (actual is None and write.sent):
                # attempts stay: the switch may still fall back later, and that
                # has to continue the backoff instead of starting over
                return

        if not self._is_entity_available(entity_id):
            return

        retry = write.attempts
        write.attempts += 1
        delay = (
            RETRY_DELAYS_MIN[retry]
            if retry < len(RETRY_DELAYS_MIN)
            else RETRY_DELAY_MAX_MIN
        )
        write.next_check = now + timedelta(minutes=delay) - TICK_JITTER
        if retry >= WARN_FROM_RETRY:
            _LOGGER.warning(
                "Window state of %s still not %s, retry %d",
                entity_id, "open" if wanted else "closed", retry,
            )
        write.sent = await self._async_write(entity_id, wanted)

    async def _async_write(self, entity_id: str, is_open: bool) -> bool:
        backend = self._get_backend(entity_id)
        if backend is None or not backend.get_device_ieee(entity_id):
            return False
        # Z2M expects a boolean (anything else is read as "closed"), ZHA 1/0
        value = is_open if isinstance(backend, Z2MBackend) else int(is_open)
        try:
            await backend.async_write_attribute(
                entity_id,
                CLUSTER_THERMOSTAT,
                ATTR_EXTERNAL_OPEN_WINDOW_DETECTED,
                value,
                manufacturer=DANFOSS_MFR_CODE,
            )
        except Exception as exc:
            self._log_command(entity_id, "window_coordination", False, str(exc))
            _LOGGER.debug("Writing window state to %s failed", entity_id, exc_info=True)
            return False
        self._log_command(
            entity_id, "window_coordination", True,
            f"window_open_external={'open' if is_open else 'closed'}",
        )
        return True
