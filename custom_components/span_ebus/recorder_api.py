"""The only module that touches the recorder.

Recorder imports stay inside the functions: the recorder is an after-dependency,
not a dependency, so the integration loads without it. Every read runs on the
recorder's executor and asks for kWh (means: W and A), so the caller does no
unit math; the adjust passes kWh too and the recorder converts.

Statistic ids are entity ids, which are not logged here.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Literal

from homeassistant.core import HomeAssistant

from .span_client.circuit_ids import Row

RECORDER = "recorder"
_UNITS = {"energy": "kWh"}
_MEAN_UNITS = {"power": "W", "electric_current": "A"}


def loaded(hass: HomeAssistant) -> bool:
    return RECORDER in hass.config.components


def is_recorded(hass: HomeAssistant, entity_id: str) -> bool:
    from homeassistant.components.recorder import is_entity_recorded

    return bool(is_entity_recorded(hass, entity_id))


def _instance(hass: HomeAssistant) -> Any:
    from homeassistant.components.recorder import get_instance

    return get_instance(hass)


async def async_block_till_done(hass: HomeAssistant) -> None:
    """Wait until the recorder has worked through everything queued so far."""
    await _instance(hass).async_block_till_done()


def _start(value: Any) -> datetime:
    """A row's start: a timestamp on current HA, a datetime on older."""
    if isinstance(value, datetime):
        return value.astimezone(UTC)
    return datetime.fromtimestamp(float(value), UTC)


async def has_sum(hass: HomeAssistant, statistic_id: str) -> bool:
    """Whether the statistic exists and keeps a sum."""
    from homeassistant.components.recorder.statistics import get_metadata

    meta = await _instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_ids={statistic_id})
    )
    found = meta.get(statistic_id)
    return bool(found and found[1].get("has_sum"))


async def last_short_term(
    hass: HomeAssistant, statistic_id: str, types: Iterable[str]
) -> dict[str, Any] | None:
    """The newest 5-minute row of the statistic, in kWh, or None."""
    from homeassistant.components.recorder.statistics import get_last_short_term_statistics

    wanted = set(types)
    rows = await _instance(hass).async_add_executor_job(
        lambda: get_last_short_term_statistics(hass, 1, statistic_id, True, wanted)
    )
    found = rows.get(statistic_id) or []
    return dict(found[0]) if found else None


async def sums(
    hass: HomeAssistant,
    statistic_id: str,
    start: datetime,
    end: datetime,
    period: Literal["5minute", "hour"],
) -> list[tuple[datetime, float]]:
    """(row start in UTC, sum in kWh) for rows in [start, end), oldest first."""
    from homeassistant.components.recorder.statistics import statistics_during_period

    rows = await _instance(hass).async_add_executor_job(
        lambda: statistics_during_period(hass, start, end, {statistic_id}, period, _UNITS, {"sum"})
    )
    out = [
        (_start(row["start"]), float(row["sum"]))
        for row in rows.get(statistic_id) or []
        if row.get("sum") is not None
    ]
    return sorted((when, total) for when, total in out if start <= when < end)


async def means(
    hass: HomeAssistant,
    statistic_ids: Iterable[str],
    start: datetime,
    end: datetime,
    period: Literal["5minute", "hour"],
) -> dict[str, dict[datetime, float]]:
    """Statistic id -> {row start in UTC: mean} for rows in [start, end), in one
    read. Power comes in W and current in A. Ids with no rows are left out.
    """
    from homeassistant.components.recorder.statistics import statistics_during_period

    wanted = set(statistic_ids)
    if not wanted:
        return {}
    rows = await _instance(hass).async_add_executor_job(
        lambda: statistics_during_period(hass, start, end, wanted, period, _MEAN_UNITS, {"mean"})
    )
    out: dict[str, dict[datetime, float]] = {}
    for statistic_id, found in rows.items():
        series = {
            when: float(row["mean"])
            for row in found or []
            if row.get("mean") is not None and start <= (when := _start(row["start"])) < end
        }
        if series:
            out[statistic_id] = series
    return out


async def mins(
    hass: HomeAssistant, statistic_ids: Iterable[str], start: datetime, end: datetime
) -> dict[str, list[float]]:
    """Statistic id -> hourly minimum power in W over [start, end), in one read.
    Ids with no rows are left out.
    """
    from homeassistant.components.recorder.statistics import statistics_during_period

    wanted = set(statistic_ids)
    if not wanted:
        return {}
    rows = await _instance(hass).async_add_executor_job(
        lambda: statistics_during_period(hass, start, end, wanted, "hour", _MEAN_UNITS, {"min"})
    )
    out = {
        statistic_id: [float(row["min"]) for row in found or [] if row.get("min") is not None]
        for statistic_id, found in rows.items()
    }
    return {statistic_id: lows for statistic_id, lows in out.items() if lows}


def adjust(hass: HomeAssistant, statistic_id: str, start: datetime, kwh: float) -> None:
    """Queue adding `kwh` to the statistic's sum from `start` on. Not idempotent."""
    _instance(hass).async_adjust_statistics(statistic_id, start, kwh, "kWh")


_EPOCH = datetime.fromtimestamp(0, UTC)
_ROW_TYPES = {"state", "sum", "mean", "min", "max", "last_reset"}


async def read_rows(hass: HomeAssistant, statistic_id: str) -> list[Row]:
    """Every stored hourly row of the statistic, oldest first, in its stored units."""
    from homeassistant.components.recorder.statistics import statistics_during_period

    rows = await _instance(hass).async_add_executor_job(
        lambda: statistics_during_period(
            hass, _EPOCH, None, {statistic_id}, "hour", None, _ROW_TYPES
        )
    )
    out = [
        Row(
            _start(row["start"]),
            row.get("state"),
            row.get("sum"),
            row.get("mean"),
            row.get("min"),
            row.get("max"),
            _reset(row.get("last_reset")),
        )
        for row in rows.get(statistic_id) or []
    ]
    return sorted(out, key=lambda row: row.start)


def _reset(value: Any) -> datetime | None:
    if value is None:
        return None
    return _start(value)


async def metadata(hass: HomeAssistant, statistic_id: str) -> dict[str, Any] | None:
    """The statistic's stored metadata (units, has_sum, has_mean), or None."""
    from homeassistant.components.recorder.statistics import get_metadata

    meta = await _instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_ids={statistic_id})
    )
    found = meta.get(statistic_id)
    return dict(found[1]) if found else None


def import_rows(
    hass: HomeAssistant,
    statistic_id: str,
    meta: dict[str, Any],
    rows: Iterable[Row],
) -> None:
    """Queue hourly rows into the statistic. A row at a start already stored replaces it."""
    from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
    from homeassistant.components.recorder.statistics import async_import_statistics

    metadata_in = StatisticMetaData(
        has_mean=bool(meta.get("has_mean")),
        has_sum=bool(meta.get("has_sum")),
        name=meta.get("name"),
        source=RECORDER,
        statistic_id=statistic_id,
        unit_of_measurement=meta.get("unit_of_measurement"),
    )
    data = []
    for row in rows:
        item = StatisticData(start=row.start)
        for key in ("state", "sum", "mean", "min", "max", "last_reset"):
            value = getattr(row, key)
            if value is not None:
                item[key] = value  # type: ignore[literal-required]
        data.append(item)
    if data:
        async_import_statistics(hass, metadata_in, data)


def clear(hass: HomeAssistant, statistic_ids: list[str]) -> None:
    """Queue deleting every row of the statistics."""
    _instance(hass).async_clear_statistics(statistic_ids)
