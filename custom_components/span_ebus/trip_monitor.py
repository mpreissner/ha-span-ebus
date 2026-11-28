"""Runs the breaker trip monitor for a local entry: reads the circuits' history,
watches the transport, keeps open alerts across restarts and sends the messages.
The rules are in `span_client.local.trips`.

It only reads the panel. Circuit names are the user's labels; nothing here logs
them or a notification target.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from . import recorder_api
from .const import DOMAIN
from .span_client.local import model, trips
from .span_client.local.health import Transport
from .transport import SpanTransportManager

_LOGGER = logging.getLogger(__name__)

MESSAGE_SELECTOR = "trip_message"
NOTE_SELECTOR = "trip_note"
_POWER_KEY = "meter/active-power"
_TICK = timedelta(seconds=1)
_REQUALIFY = timedelta(days=1)


def _store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.trips")


async def async_remove(hass: HomeAssistant, entry_id: str) -> None:
    await _store(hass, entry_id).async_remove()


async def _async_read_history(
    hass: HomeAssistant, panel_key: str, circuit_ids: list[str]
) -> dict[str, list[float] | None]:
    """Each circuit's hourly minimums; None where its power sensor isn't recorded."""
    history: dict[str, list[float] | None] = dict.fromkeys(circuit_ids)
    if not recorder_api.loaded(hass):
        return history
    registry = er.async_get(hass)
    statistic_ids: dict[str, str] = {}
    for device_id in circuit_ids:
        uid = model.circuit_uid(panel_key, device_id, _POWER_KEY)
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, uid)
        if entity_id and recorder_api.is_recorded(hass, entity_id):
            statistic_ids[entity_id] = device_id
    end = dt_util.utcnow()
    found = await recorder_api.mins(
        hass, statistic_ids, end - timedelta(days=trips.HISTORY_DAYS), end
    )
    for entity_id, device_id in statistic_ids.items():
        history[device_id] = found.get(entity_id, [])
    return history


async def _async_texts(
    hass: HomeAssistant, selector: str, english: dict[str, str]
) -> dict[str, str]:
    """Text kept as selector options: placeholders and messages aren't translated."""
    strings = await async_get_translations(hass, hass.config.language, "selector", {DOMAIN})
    prefix = f"component.{DOMAIN}.selector.{selector}.options."
    return {key: strings.get(prefix + key, text) for key, text in english.items()}


async def async_history_note(
    hass: HomeAssistant, transport: SpanTransportManager, options: Mapping[str, Any]
) -> str:
    """Which circuits the history covers and which it suggests, for the options
    form. Read when the form opens, whether or not the monitor is on.
    """
    circuits = trips.circuit_choices(transport.snapshot, ())
    verdicts = None
    if recorder_api.loaded(hass):
        try:
            history = await _async_read_history(hass, transport.panel_key, list(circuits))
        except Exception as err:  # noqa: BLE001 — the form must still open
            _LOGGER.warning("trip monitor: statistics not read: %s", type(err).__name__)
        else:
            verdicts = trips.choose(
                circuits,
                history,
                always=options.get(trips.ALWAYS, ()),
                never=options.get(trips.NEVER, ()),
            )
    texts = await _async_texts(hass, NOTE_SELECTOR, trips.NOTES)
    return trips.history_note(texts, verdicts, circuits)


class TripMonitor:
    """One local panel's monitor. Created only while the option is on."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, transport: SpanTransportManager
    ) -> None:
        self._hass = hass
        self.transport = transport
        options = entry.options
        self._targets = tuple(options.get(trips.TARGETS, ()))
        self._always = frozenset(options.get(trips.ALWAYS, ()))
        self._never = frozenset(options.get(trips.NEVER, ()))
        self.critical = frozenset(options.get(trips.CRITICAL, ()))
        self._store = _store(hass, entry.entry_id)
        self.tracker = trips.TripTracker(trips.hold_seconds(options))
        self.verdicts: dict[str, trips.Verdict] = {}
        self._history: dict[str, list[float] | None] = {}
        self._listeners: list[CALLBACK_TYPE] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._started = False  # Home Assistant is up, so statistics can be read
        self._reading: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        # Alerts waiting to share a message: id -> (name, since), per direction.
        self._pending: dict[bool, dict[str, tuple[str, float]]] = {True: {}, False: {}}
        self._cancel_send: dict[bool, CALLBACK_TYPE] = {}

    async def async_start(self) -> None:
        alerts = trips.alerts_from_store(await self._store.async_load())
        self.tracker.alerts.update(alerts)
        if self.tracker.drop(self._never):
            await self._save()
        self._rejudge()
        self._unsubs = [
            self.transport.async_add_model_listener(self._on_snapshot),
            self.transport.async_add_listener(self._evaluate),
            async_track_time_interval(self._hass, self._tick, _TICK),
            async_track_time_interval(self._hass, self._requalify, _REQUALIFY),
            async_at_started(self._hass, self._requalify),
        ]

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []
        self._listeners.clear()
        if self._reading is not None:
            self._reading.cancel()
        for opened in (True, False):  # don't lose a message to a reload
            self._send_group(opened)
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=10)

    @callback
    def async_add_listener(self, listener: CALLBACK_TYPE) -> CALLBACK_TYPE:
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    @callback
    def _notify_listeners(self) -> None:
        for listener in list(self._listeners):
            listener()

    # --- which circuits -----------------------------------------------------

    @callback
    def _requalify(self, _now: object = None) -> None:
        """Read the history again, unless a read is already running."""
        self._started = True
        if self._reading is None or self._reading.done():
            self._reading = self._hass.async_create_task(self._async_read_history())

    async def _async_read_history(self) -> None:
        # Again if circuits turned up while it was reading.
        while await self._async_read_once():
            pass

    async def _async_read_once(self) -> bool:
        """Read and judge every circuit; True if there are now others to read."""
        circuit_ids = list(trips.candidates(self.transport.snapshot))
        try:
            history = await _async_read_history(self._hass, self.transport.panel_key, circuit_ids)
        except Exception as err:  # noqa: BLE001 — keep what was read before
            _LOGGER.warning("trip monitor: statistics not read: %s", type(err).__name__)
            return False
        self._history = history
        self._rejudge()
        _LOGGER.info(
            "trip monitor: watching %d of %d circuits",
            sum(v.monitored for v in self.verdicts.values()),
            len(self.verdicts),
        )
        return bool(set(trips.candidates(self.transport.snapshot)) - set(circuit_ids))

    @callback
    def _rejudge(self) -> None:
        circuit_ids = set(trips.candidates(self.transport.snapshot)) | set(self.tracker.alerts)
        verdicts = trips.choose(
            circuit_ids,
            self._history,
            always=self._always,
            never=self._never,
            open_alerts=self.tracker.alerts,
        )
        if verdicts != self.verdicts:
            self.verdicts = verdicts
            self._notify_listeners()

    # --- watching -----------------------------------------------------------

    @callback
    def _on_snapshot(self, snapshot: model.Snapshot) -> None:
        circuit_ids = set(trips.candidates(snapshot))
        if circuit_ids - set(self.verdicts):
            self._rejudge()
            if self._started:
                self._requalify()
        self._evaluate()

    @callback
    def _tick(self, _now: object = None) -> None:
        self._evaluate()

    @callback
    def _evaluate(self) -> None:
        snapshot = self.transport.snapshot
        local = self.transport.shown is Transport.LOCAL and not snapshot.restored
        readings = {
            device_id: trips.reading(snapshot.circuits.get(device_id), local=local)
            for device_id in self.verdicts
        }
        now = time.monotonic()
        heard = self.transport.received_at
        opened, cleared = self.tracker.update(
            readings,
            self.verdicts,
            now=now,
            wall=time.time(),
            fresh=heard is not None and now - heard <= trips.FRESH_S,
        )
        if not opened and not cleared:
            return
        for device_id in opened:
            self._queue(True, device_id, self.tracker.alerts[device_id].since)
        for device_id in cleared:
            self._queue(False, device_id, time.time())
        self._spawn(self._save())
        self._rejudge()
        self._notify_listeners()

    async def _save(self) -> None:
        await self._store.async_save(trips.alerts_to_store(self.tracker.alerts))

    def _spawn(self, coroutine) -> None:
        task = self._hass.async_create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # --- messages -----------------------------------------------------------

    def name(self, device_id: str) -> str:
        circuit = self.transport.snapshot.circuits.get(device_id)
        return model.circuit_label(circuit) if circuit is not None else "A circuit"

    @callback
    def _queue(self, opened: bool, device_id: str, since: float) -> None:
        _LOGGER.warning(
            "trip monitor: a circuit %s", "lost its load" if opened else "has power again"
        )
        self._pending[opened][device_id] = (self.name(device_id), since)
        if opened not in self._cancel_send:

            @callback
            def send(_now: object) -> None:
                self._cancel_send.pop(opened, None)
                self._send_group(opened)

            self._cancel_send[opened] = async_call_later(self._hass, trips.GROUP_S, send)

    @callback
    def _send_group(self, opened: bool) -> None:
        if cancel := self._cancel_send.pop(opened, None):
            cancel()
        group, self._pending[opened] = self._pending[opened], {}
        if group and self._targets:
            # One critical circuit makes the whole message critical; restores never are.
            critical = opened and not self.critical.isdisjoint(group)
            self._spawn(self._async_send(opened, list(group.values()), critical))

    async def _async_send(
        self, opened: bool, group: list[tuple[str, float]], critical: bool
    ) -> None:
        texts = await _async_texts(self._hass, MESSAGE_SELECTOR, trips.MESSAGES)
        when = dt_util.as_local(dt_util.utc_from_timestamp(min(since for _, since in group)))
        title, body = trips.message(
            texts,
            opened=opened,
            names=sorted(name for name, _ in group),
            time=when.strftime("%H:%M"),
        )
        await asyncio.gather(
            *(self._async_send_one(t, title, body, critical) for t in self._targets)
        )

    async def _async_send_one(self, target: str, title: str, body: str, critical: bool) -> None:
        service, data = trips.service_call(target, title, body, critical=critical)
        try:
            # Entity calls to a missing entity succeed silently, so check first.
            if "entity_id" in data and self._hass.states.get(data["entity_id"]) is None:
                raise LookupError
            await self._hass.services.async_call("notify", service, data, blocking=True)
        except Exception as err:  # noqa: BLE001 — one bad target must not stop the rest
            _LOGGER.warning("trip monitor: a notification was not sent: %s", type(err).__name__)
