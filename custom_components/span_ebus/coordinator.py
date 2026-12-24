"""Coordinator: runs the vendored cloud backend and pushes frames into HA.

The backend streams telemetry on its own daemon thread and invokes our
callbacks from there. Home Assistant is single-threaded asyncio, so every
callback is marshaled onto the event loop with `call_soon_threadsafe`. A frame
carrying readings brings ~90 of them at once, so we buffer and coalesce into a
single `async_set_updated_data` per loop iteration rather than waking HA ninety
times. How often such a frame arrives is the panel's uplink talking — ~1-2/sec on
ethernet, 1/min on cellular backup (CLOUD-FLOW.md §6) — so nothing here assumes a
rate; the coalescing earns its place at the fast end and costs nothing at the
slow one.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import CONF_LOCAL_SERIAL, DOMAIN, MANUFACTURER, MODEL
from .energy import EnergyLedger
from .span_client.backend import (
    CloudBackend,
    PanelInfo,
    SiteInfo,
    SiteStream,
    device_name,
    panel_identity,
    same_serial,
    stream_identity,
)
from .span_client.cloud_traits import CircuitInfo
from .span_client.link import link_from_options
from .span_client.models import EnergySample, PanelSchema, PropertySpec, Reading

_LOGGER = logging.getLogger(__name__)

# If the channel is silent this long after start, say so. Entities only exist
# once a frame describes them, so a quiet stream otherwise looks like a broken
# integration with an empty log.
SCHEMA_GRACE_SECONDS = 60

# A push integration has no natural notion of "stale": an entity keeps its last
# value until something says otherwise, so a dead stream looks exactly like a
# panel at constant load — and the recorder writes that flat line into history as
# though it were measured. Past this much silence the entities stop claiming
# their value is current and go unavailable, which is the honest reading and
# leaves a visible gap instead of a plausible lie.
#
# Comfortably longer than the backend's own FRAME_SILENCE_SECONDS watchdog plus a
# reconnect, so an ordinary reattach does not blink every entity in the panel.
#
# Sized against the *slowest* cadence we have measured, not the typical one. Only
# frames carrying readings refresh this clock, and how often those arrive is set
# by the panel's own uplink: ~1-2/sec on ethernet, but 1/min when the panel fails
# over to cellular backup (measured 2026-09 — CLOUD-FLOW.md §6). At 60s intervals
# the previous 180s was thinner than it looks, because the worst ordinary case is
# a frame, then a dead socket (FRAME_SILENCE_SECONDS, 90s), then a reattach
# (RECONNECT_BACKOFF_MAX_SECONDS, 60s), then a wait for the next publish (60s) —
# 210s of honest silence, which would have blinked every entity in the panel. A
# cellular failover is when the panel is most worth reading, so it is the last
# moment to mark it unavailable.
STALE_AFTER_SECONDS = 300.0
STALE_CHECK_INTERVAL = timedelta(seconds=30)

# Energy is not pushed — it is read back from SPAN's own meters on a timer (see
# `span_client.cloud_history`). A minute is fast enough that the Energy
# dashboard moves while you watch it, and one poll costs ~18 kB against the
# megabytes the realtime stream carries in the same minute.
ENERGY_POLL_INTERVAL = timedelta(seconds=60)

# The ledger is the entities' memory, so it has to survive a restart; it is also
# rewritten every poll, so it is not written straight through to disk.
ENERGY_STORE_VERSION = 1
ENERGY_SAVE_DELAY_SECONDS = 30


def energy_store(hass: HomeAssistant, entry_id: str, panel_key: str | None = None) -> Store:
    """The store holding the energy totals: the entry's own for the panel that owns
    its identity, one per panel otherwise (the same circuit key exists on every
    panel)."""
    scope = f"{entry_id}.{panel_key}" if panel_key else entry_id
    return Store(hass, ENERGY_STORE_VERSION, f"{DOMAIN}.{scope}.energy")


@dataclass
class _Platform:
    """One platform's claim on the schema: which specs it wants, and what it has.

    Each platform keeps its own `seen` set because they partition the schema —
    the sensor platform must not build an entity for the relay property, and the
    switch platform must not build one for power.
    """

    adder: Callable[[list[PropertySpec]], None]
    wants: Callable[[PropertySpec], bool]
    seen: set[str] = field(default_factory=set)


class SpanCloudCoordinator(DataUpdateCoordinator[dict[str, Reading]]):
    """Owns the streaming backend and the latest reading per property key."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        token_path: Path,
        device_uuid: str,
        user_id: str | None,
        serial: str | None,
        site: SiteInfo | None = None,
        primary_panel: str | None = None,
        stream: SiteStream | None = None,
        panel: PanelInfo | None = None,
    ) -> None:
        # No update_interval: this is push, not poll.
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=None, config_entry=entry)
        self.entry = entry
        self.schema: PanelSchema | None = None
        # The site this coordinator streams, or None for the legacy single-stream
        # setup. Its serial and model name the HA device.
        self.site = site
        self.model = site.model if site else MODEL
        # The board behind this device, where its key isn't its serial. Without a
        # serial there is no serial or model to show.
        self._board: PanelInfo | None = None
        self._device_name: str | None = None
        if stream is not None and panel is not None and site is not None:
            # One device of a site whose stream it shares with the others.
            identity = panel_identity(
                site, panel, device_uuid=device_uuid, serial=serial, primary_panel=primary_panel
            )
            self.model = panel.model
            self._device_name = device_name(panel, stream.routes)
            self._board = panel
            self._backend = stream.panel_backend(
                panel.key, identity.serial, on_auth_failed=self._on_auth_failed
            )
        else:
            identity = stream_identity(
                site, device_uuid=device_uuid, serial=serial, primary_panel=primary_panel
            )
            self._backend = CloudBackend(
                token_path,
                identity.device_uuid,
                user_id=user_id,
                serial=identity.serial,
                on_auth_failed=self._on_auth_failed,
                site_id=site.site_id if site else None,
            )
            if site and site.lead.serial and site.lead.key != site.lead.serial:
                self._board = site.lead
        self._serial = identity.serial
        # The picker key of the panel this streams, as a link records it.
        self.cloud_key: str | None = (
            panel.key if panel is not None else site.lead.key if site is not None else None
        )
        self._buffer: dict[str, Reading] = {}
        self._buffer_lock = threading.Lock()
        self._flush_scheduled = False
        self._platforms: list[_Platform] = []
        self._cancel_grace: Callable[[], None] | None = None
        self._cancel_stale_check: Callable[[], None] | None = None
        # Monotonic time of the last batch of readings, and the liveness we last
        # told the entities about, so a transition is logged and pushed once
        # rather than on every check.
        self._last_frame: float | None = None
        self._reported_live = True

        # Measured energy: a running total per property key, its store, and the
        # entities watching it. Energy has its own listener list because it moves
        # once a minute while readings move twice a second — waking every power
        # sensor in the panel to announce a kilowatt-hour would be pure noise.
        self._ledger = EnergyLedger()
        self._energy_store = energy_store(hass, entry.entry_id, identity.store_panel_key)
        self._energy_listeners: list[Callable[[], None]] = []
        self._cancel_energy_poll: Callable[[], None] | None = None
        self._energy_failures = 0
        self._running = False
        # Start and stop await I/O; a stop during a start must not interleave.
        self._lifecycle = asyncio.Lock()

    # --- lifecycle ---------------------------------------------------------

    async def async_start(self) -> None:
        """Start the backend thread. Non-blocking; frames arrive shortly after.

        Callable again after `async_stop`: a linked entry stops its cloud on
        failback and starts it on the next failover.
        """
        async with self._lifecycle:
            if self._running:
                return
            if self.data is None:
                self.data = {}
            self._ledger.load(await self._energy_store.async_load())
            self._backend.start(self._on_schema, self._on_reading)
            self._running = True
            self._cancel_grace = async_call_later(
                self.hass, SCHEMA_GRACE_SECONDS, self._warn_if_silent
            )
            self._cancel_stale_check = async_track_time_interval(
                self.hass, self._check_staleness, STALE_CHECK_INTERVAL
            )
            # The first poll only marks where the meters stand; it is the second
            # one that adds anything, which is why nothing here polls immediately.
            self._cancel_energy_poll = async_track_time_interval(
                self.hass, self._poll_energy, ENERGY_POLL_INTERVAL
            )

    async def async_shutdown(self) -> None:
        await super().async_shutdown()
        await self.async_stop()

    async def async_stop(self) -> None:
        """Stop streaming but stay usable: `async_start` resumes it.

        Entities go unavailable, since the stream is no longer live.
        """
        async with self._lifecycle:
            # Once only: a shared site stream counts its attached panels.
            if not self._running:
                return
            for cancel in (self._cancel_grace, self._cancel_stale_check, self._cancel_energy_poll):
                if cancel is not None:
                    cancel()
            self._cancel_grace = self._cancel_stale_check = self._cancel_energy_poll = None
            try:
                # Force the delayed save out: unloading an entry is not a Home
                # Assistant stop, so nothing else will flush it, and a lost write
                # means the totals restart from an old mark and re-count what
                # came after it.
                await self._energy_store.async_save(self._ledger.as_dict())
            finally:
                try:
                    await self.hass.async_add_executor_job(self._backend.stop)
                finally:
                    self._running = False
                    self._last_frame = None
                    self._reported_live = True
                    self.async_update_listeners()

    # --- authentication ----------------------------------------------------

    def _on_auth_failed(self, reason: str) -> None:
        """Backend thread: the stored credentials are dead. Ask for new ones."""
        self.hass.loop.call_soon_threadsafe(self._start_reauth, reason)

    @callback
    def _start_reauth(self, reason: str) -> None:
        """Raise Home Assistant's "Reconfigure" prompt for this entry.

        The backend keeps retrying in the background, so without this a revoked
        refresh token is an integration that quietly never works again: the log
        fills with auth errors and the UI shows nothing amiss. `async_start_reauth`
        is a no-op when a flow is already open for the entry, so the latch in the
        backend and this together mean exactly one prompt.
        """
        _LOGGER.debug("starting reauth flow: %s", reason)
        self.entry.async_start_reauth(self.hass)

    # --- liveness ----------------------------------------------------------

    @property
    def stream_is_live(self) -> bool:
        """False once the stream has been silent long enough to distrust the data.

        Entities consult this in `available`, so a stalled stream shows as
        unavailable rather than as fresh-looking numbers that stopped moving.
        """
        if self._last_frame is None:
            return False
        return (time.monotonic() - self._last_frame) < STALE_AFTER_SECONDS

    @callback
    def _check_staleness(self, _now) -> None:
        """Push a liveness change out to the entities.

        Only a transition does anything: `available` is a pull, but nothing polls
        it, so entities keep advertising the old answer until something writes
        state. Readings arriving take the other edge (see `_flush`).
        """
        if self.stream_is_live or not self._reported_live:
            return
        self._reported_live = False
        _LOGGER.warning(
            "No SPAN telemetry for %.0fs; marking entities unavailable rather than "
            "leaving them on their last values. The backend reattaches on its own — "
            "look for a cloud stream error above if this persists.",
            STALE_AFTER_SECONDS,
        )
        self.async_update_listeners()

    @callback
    def _warn_if_silent(self, _now) -> None:
        self._cancel_grace = None
        if self.schema is not None:
            return
        _LOGGER.warning(
            "No SPAN telemetry after %ds, so no entities have been created. "
            "Entities are built from the first frame SPAN publishes, and SPAN only "
            "publishes once our SubscribeAndGetTraits registration is accepted — "
            "look for a subscribe error above. Reloading the integration retries "
            "the whole handshake.",
            SCHEMA_GRACE_SECONDS,
        )

    # --- entity registration ----------------------------------------------

    @property
    def serial(self) -> str:
        """The panel serial entities are keyed and grouped under."""
        if self.schema is not None:
            return self.schema.serial
        if self._serial:
            return self._serial
        return "span-cloud"

    def device_info(self) -> DeviceInfo:
        """One HA device per panel, named by model so two panels are told apart."""
        board = self._board
        serial = board.serial if board else self.serial
        return DeviceInfo(
            identifiers={(DOMAIN, self.serial)},
            name=self._device_name or self._linked_name() or f"SPAN {self.model} {serial}",
            manufacturer=MANUFACTURER,
            model=self.model if serial else None,
            serial_number=serial,
        )

    def traits(self) -> tuple[dict[int, CircuitInfo], dict[int, int]]:
        """The circuits and feeder kinds the backend last read from SPAN."""
        return self._backend.traits()

    def site_history_target(self) -> tuple[str, int] | None:
        """Where SPAN keeps the site's metered history, once a frame has named it."""
        return self._backend.site_history_target()

    def _linked_name(self) -> str | None:
        """A panel added locally is named by its entry, whichever transport is live.

        SPAN can list the panel under a serial unlike its own, so the link's
        cloud key counts as well as the serial.
        """
        if CONF_LOCAL_SERIAL not in self.entry.data:
            return None
        if same_serial(self.serial, self.entry.data[CONF_LOCAL_SERIAL]):
            return self.entry.title
        link = link_from_options(self.entry.options)
        if link is not None and self.cloud_key is not None and self.cloud_key == link.cloud_key:
            return self.entry.title
        return None

    @callback
    def register_entity_adder(
        self,
        adder: Callable[[list[PropertySpec]], None],
        wants: Callable[[PropertySpec], bool],
    ) -> None:
        """Let a platform create entities for the specs it claims, as they arrive.

        Platforms register before the first frame, so `wants` is also replayed
        against a schema that has already landed (a reload, or a second platform
        setting up late).
        """
        platform = _Platform(adder=adder, wants=wants)
        self._platforms.append(platform)
        if self.schema is not None:
            self._emit_to(platform, self.schema)

    # --- measured energy ---------------------------------------------------

    def energy_total(self, key: str) -> float | None:
        """The running kWh for a power property, or None if never metered."""
        return self._ledger.total(key)

    @property
    def energy_is_current(self) -> bool:
        """True once a poll since the last start has made up the gap."""
        return self._ledger.is_current

    @callback
    def async_add_energy_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to energy updates. Returns the unsubscribe callable."""
        self._energy_listeners.append(listener)

        @callback
        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._energy_listeners.remove(listener)

        return unsubscribe

    @callback
    def adopt_energy_total(self, key: str, total_kwh: float) -> None:
        """Carry a pre-measurement total forward, if the ledger has none.

        Versions before 0.1.13 integrated energy from the power stream, and that
        total lives in the entity's restored state rather than in the ledger.
        Adopting it means the upgrade is invisible on the dashboard; ignoring it
        would restart every meter at zero, and replacing it with SPAN's lifetime
        figure would book the difference as one hour's consumption.
        """
        self._ledger.adopt(key, total_kwh)

    async def _poll_energy(self, _now) -> None:
        """Read the meters and advance the totals.

        A failure here is a cloud hiccup, not a reason to disturb the entities:
        they keep their last totals, which are still true — a cumulative figure
        that has stopped advancing is not a lie the way a stale power reading is
        — and the next poll picks the window back up from the same cursor.
        """
        try:
            samples = await self.hass.async_add_executor_job(
                self._fetch_energy, self._ledger.covered_through_ms
            )
        except Exception as err:  # noqa: BLE001 — one bad poll must not stop the timer
            self._energy_failures += 1
            # Once loudly, then quietly: a cloud outage should not fill the log
            # with a line a minute.
            log = _LOGGER.warning if self._energy_failures == 1 else _LOGGER.debug
            log("could not read SPAN energy (attempt %d): %s", self._energy_failures, err)
            return

        if self._energy_failures:
            _LOGGER.info("SPAN energy readings resumed after %d failures", self._energy_failures)
            self._energy_failures = 0
        if not samples or not self._ledger.apply(samples):
            return

        self._energy_store.async_delay_save(self._ledger.as_dict, ENERGY_SAVE_DELAY_SECONDS)
        for listener in list(self._energy_listeners):
            listener()

    def _fetch_energy(self, covered_through_ms: int) -> list[EnergySample]:
        """Executor thread: the blocking half of `_poll_energy`."""
        return self._backend.fetch_energy(
            covered_through_ms, time_zone=self.hass.config.time_zone or "UTC"
        )

    # --- commands ----------------------------------------------------------

    async def async_send_command(self, key: str, value: str) -> None:
        """Write one settable property, e.g. `circuit-42/relay` -> `OPEN`.

        The backend call is blocking gRPC, so it runs in an executor. It also
        emits the new state through the normal reading callback, but that arrives
        on the backend thread a moment later; the local update below means the
        switch stops showing its old position as soon as the call returns.
        """
        await self.hass.async_add_executor_job(self._backend.send_command, key, value)
        data = dict(self.data or {})
        data[key] = Reading(key=key, value=value, timestamp=time.time())
        self.async_set_updated_data(data)

    # --- backend callbacks (run on the backend's thread) -------------------

    def _on_schema(self, schema: PanelSchema) -> None:
        self.hass.loop.call_soon_threadsafe(self._apply_schema, schema)

    def _on_reading(self, reading: Reading) -> None:
        with self._buffer_lock:
            self._buffer[reading.key] = reading
            if not self._flush_scheduled:
                self._flush_scheduled = True
                self.hass.loop.call_soon_threadsafe(self._flush)

    # --- loop-thread appliers ---------------------------------------------

    @callback
    def _apply_schema(self, schema: PanelSchema) -> None:
        self.schema = schema
        self._emit_new_specs(schema)

    @callback
    def _emit_new_specs(self, schema: PanelSchema) -> None:
        for platform in self._platforms:
            self._emit_to(platform, schema)

    @callback
    def _emit_to(self, platform: _Platform, schema: PanelSchema) -> None:
        new = [
            spec
            for key, spec in schema.properties.items()
            if key not in platform.seen and platform.wants(spec)
        ]
        if not new:
            return
        platform.seen.update(spec.key for spec in new)
        platform.adder(new)

    @callback
    def _flush(self) -> None:
        with self._buffer_lock:
            batch = self._buffer
            self._buffer = {}
            self._flush_scheduled = False
        self._last_frame = time.monotonic()
        if not self._reported_live:
            self._reported_live = True
            _LOGGER.info("SPAN telemetry resumed; entities are live again")
        data = dict(self.data or {})
        data.update(batch)
        self.async_set_updated_data(data)
