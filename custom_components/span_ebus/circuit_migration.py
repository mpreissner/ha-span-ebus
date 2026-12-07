"""Carry a circuit's entities and history over when the panel renumbers its nodes.

A panel that gives its circuits new node ids would otherwise get a second set of
entities, with the first set (and the Energy dashboard's entries) left behind.
Once the panel is live, any registry circuit id it no longer lists is paired with
the live id of the same circuit number (`span_client.circuit_ids`). For each pair:

- an entity already created under the new id is a duplicate: its hourly
  statistics are carried onto the old entity (energy sums continue the old
  series), then it is removed;
- the old entity keeps its entity id and takes the new unique id;
- the old device takes the new identifier (or hands its area and name to the
  device the duplicates made);
- saved trip-monitor choices are renamed.

The entry reloads afterwards so the entities that are running pick up their ids.
Entity ids are the user's: the log carries counts only.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later

from . import recorder_api
from .const import DOMAIN
from .device_lookup import device_by_identifier
from .span_client import circuit_ids
from .span_client.local import model, trips

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .transport import SpanTransportManager

_LOGGER = logging.getLogger(__name__)

# Snapshots arrive as the broker resends its retained topics; wait for them to
# settle so one pass sees every renumbered circuit.
SETTLE_SECONDS = 30
_OPTION_KEYS = (trips.TARGETS, trips.ALWAYS, trips.NEVER, trips.CRITICAL)


@callback
def async_watch(hass: HomeAssistant, entry: ConfigEntry, transport: SpanTransportManager) -> None:
    """Look at each live snapshot for circuits the registry knows by an old id."""
    cancel: CALLBACK_TYPE | None = None

    def pending() -> tuple[dict[str, str], dict[str, str]]:
        snapshot = transport.snapshot
        if snapshot.restored or not snapshot.circuits:
            return {}, {}
        uids = _unique_ids(hass, entry)
        key = transport.panel_key
        return (
            circuit_ids.plan_remap(key, uids, snapshot.circuits),
            circuit_ids.plan_lugs_remap(
                key, uids, {lid: lugs.direction for lid, lugs in snapshot.lugs.items()}
            ),
        )

    @callback
    def stop() -> None:
        nonlocal cancel
        if cancel is not None:
            cancel()
            cancel = None

    @callback
    def check(_snapshot: object = None) -> None:
        nonlocal cancel
        if cancel is not None or not any(pending()):
            return

        async def run(_now: object) -> None:
            nonlocal cancel
            cancel = None
            remap, lugs = pending()
            if (remap or lugs) and await async_migrate(
                hass, entry, transport.panel_key, remap, lugs
            ):
                hass.config_entries.async_schedule_reload(entry.entry_id)

        cancel = async_call_later(hass, SETTLE_SECONDS, run)

    entry.async_on_unload(stop)
    entry.async_on_unload(transport.async_add_model_listener(check))
    check()


def _unique_ids(hass: HomeAssistant, entry: ConfigEntry) -> list[str]:
    registry = er.async_get(hass)
    return [
        item.unique_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if item.platform == DOMAIN
    ]


async def async_migrate(
    hass: HomeAssistant,
    entry: ConfigEntry,
    panel_key: str,
    remap: dict[str, str],
    lugs: dict[str, str] | None = None,
) -> bool:
    """Apply `remap` (old circuit id -> new) and `lugs` (old lugs id -> new).
    True if anything changed.
    """
    registry = er.async_get(hass)
    moved = merged = failed = 0
    for item in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
        if item.platform != DOMAIN:
            continue
        new_uid = circuit_ids.remap_uid(panel_key, item.unique_id, remap)
        if new_uid is None and lugs:
            new_uid = circuit_ids.remap_uid(panel_key, item.unique_id, lugs, "lugs")
        if new_uid is None:
            continue
        twin = registry.async_get_entity_id(item.domain, DOMAIN, new_uid)
        if twin is not None:
            try:
                if await _async_carry_history(hass, twin, item.entity_id):
                    merged += 1
            except Exception:  # noqa: BLE001 — leave this one for the next pass
                failed += 1
                continue
            registry.async_remove(twin)
        registry.async_update_entity(item.entity_id, new_unique_id=new_uid)
        moved += 1
    if failed:
        # Devices and options wait with the entities that stayed: a retry needs
        # the old ids to pair them again.
        _LOGGER.warning("Could not carry the history of %d entities; will retry", failed)
        return bool(moved)
    devices = _move_devices(hass, entry, panel_key, remap)
    if lugs:
        devices += _move_devices(hass, entry, panel_key, lugs, "lugs")
    renamed = _remap_options(hass, entry, remap)
    if failed:
        _LOGGER.warning(
            "Could not carry the history of %d entities; they stay as they were", failed
        )
    _LOGGER.info(
        "Panel renumbered %d devices: %d entities moved, %d histories carried, %d devices moved",
        len(remap) + len(lugs or {}),
        moved,
        merged,
        devices,
    )
    return bool(moved or devices or renamed)


async def _async_carry_history(hass: HomeAssistant, twin_id: str, old_id: str) -> bool:
    """Put the twin's hourly statistics under the old entity, then drop the twin's."""
    if not recorder_api.loaded(hass):
        return False
    new_rows = await recorder_api.read_rows(hass, twin_id)
    if not new_rows:
        return False
    old_rows = await recorder_api.read_rows(hass, old_id)
    meta = await recorder_api.metadata(hass, old_id) or await recorder_api.metadata(hass, twin_id)
    if meta is None:
        return False
    carried = circuit_ids.merge_rows(old_rows, new_rows)
    if carried:
        recorder_api.import_rows(hass, old_id, meta, carried)
    recorder_api.clear(hass, [twin_id])
    return bool(carried)


def _move_devices(
    hass: HomeAssistant,
    entry: ConfigEntry,
    panel_key: str,
    remap: dict[str, str],
    cls: str = model.CIRCUIT_CLASS,
) -> int:
    registry = dr.async_get(hass)
    moved = 0
    for old, new in remap.items():
        old_ident = (DOMAIN, f"{panel_key}_{cls}/{old}")
        new_ident = (DOMAIN, f"{panel_key}_{cls}/{new}")
        device = device_by_identifier(registry, old_ident, entry.entry_id)
        if device is None:
            continue
        other = device_by_identifier(registry, new_ident, entry.entry_id)
        if other is None:
            registry.async_update_device(device.id, new_identifiers={new_ident})
        else:
            # The duplicates made this device: it keeps the user's area and name.
            changes = {
                key: getattr(device, key)
                for key in ("area_id", "name_by_user")
                if getattr(device, key) and not getattr(other, key)
            }
            if changes:
                registry.async_update_device(other.id, **changes)
            registry.async_remove_device(device.id)
        moved += 1
    return moved


def _remap_options(hass: HomeAssistant, entry: ConfigEntry, remap: dict[str, str]) -> bool:
    options = dict(entry.options)
    changed = False
    for key in _OPTION_KEYS:
        values = options.get(key)
        if isinstance(values, list | tuple):
            swapped = circuit_ids.remap_ids(values, remap)
            if swapped != list(values):
                options[key] = swapped
                changed = True
    if changed:
        hass.config_entries.async_update_entry(entry, options=options)
    return changed
