"""The breaker trip monitor's entities: "Possible trip" per monitored circuit, and
the panel's "Monitored circuits" count.

Both sit on the panel device. An entry with the monitor off creates neither.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .local_entity import panel_device_info
from .span_client.local import model
from .span_client.local.health import Transport
from .trip_monitor import TripMonitor


class _TripEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry, monitor: TripMonitor) -> None:
        self._monitor = monitor
        self._attr_device_info = panel_device_info(entry, monitor.transport.snapshot)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._monitor.async_add_listener(self.async_write_ha_state))
        self.async_on_remove(self._monitor.transport.async_add_listener(self.async_write_ha_state))


class SpanPossibleTripSensor(_TripEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "possible_trip"

    def __init__(self, entry: ConfigEntry, monitor: TripMonitor, device_id: str) -> None:
        super().__init__(entry, monitor)
        self._device_id = device_id
        self._attr_unique_id = model.circuit_uid(
            monitor.transport.panel_key, device_id, "trip/possible"
        )
        self._attr_translation_placeholders = {"circuit": monitor.name(device_id)}

    @property
    def available(self) -> bool:
        verdict = self._monitor.verdicts.get(self._device_id)
        if verdict is None or not verdict.monitored:
            return False
        # An open alert stays on through a cloud spell.
        return self.is_on or self._monitor.transport.shown is Transport.LOCAL

    @property
    def is_on(self) -> bool:
        return self._device_id in self._monitor.tracker.alerts

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        alert = self._monitor.tracker.alerts.get(self._device_id)
        verdict = self._monitor.verdicts.get(self._device_id)
        return {
            "since": dt_util.utc_from_timestamp(alert.since).isoformat() if alert else None,
            "idle_watts": verdict.idle_w if verdict else None,
            "critical": self._device_id in self._monitor.critical,
        }


class SpanMonitoredCircuitsSensor(_TripEntity, SensorEntity):
    _attr_translation_key = "monitored_circuits"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, monitor: TripMonitor) -> None:
        super().__init__(entry, monitor)
        self._attr_unique_id = f"{monitor.transport.panel_key}_trip_monitored"

    @property
    def native_value(self) -> int:
        return sum(verdict.monitored for verdict in self._monitor.verdicts.values())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        monitored: list[str] = []
        others: dict[str, list[str]] = {}
        critical: dict[str, list[str]] = {}
        for device_id, verdict in self._monitor.verdicts.items():
            name = self._monitor.name(device_id)
            if device_id in self._monitor.critical:
                key = "critical" if verdict.monitored else "critical_not_monitored"
                critical.setdefault(key, []).append(name)
            if verdict.monitored:
                monitored.append(name)
            else:
                others.setdefault(verdict.reason.value, []).append(name)
        return {
            "monitored": sorted(monitored),
            **{key: sorted(names) for key, names in sorted({**others, **critical}.items())},
        }


@callback
def async_setup_trips(
    entry: ConfigEntry, monitor: TripMonitor, async_add_entities: AddEntitiesCallback
) -> None:
    """Add a "Possible trip" sensor for each circuit as it becomes monitored."""
    added: set[str] = set()

    @callback
    def add() -> None:
        new = [d for d, v in monitor.verdicts.items() if v.monitored and d not in added]
        if new:
            added.update(new)
            async_add_entities([SpanPossibleTripSensor(entry, monitor, d) for d in new])

    entry.async_on_unload(monitor.async_add_listener(add))
    add()
