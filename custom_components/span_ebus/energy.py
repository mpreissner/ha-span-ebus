"""Turning SPAN's metered intervals into a running energy total.

The panel meters energy itself and reports it as buckets — "0.0175 kWh between
17:15 and 17:30" — never as a counter. Home Assistant wants the opposite: one
number per entity that only ever goes up. This is the piece in between, kept
deliberately free of any Home Assistant import so it can be tested on its own;
the suite runs without `homeassistant` installed, and this is the part worth
testing.

Two facts about the data shape everything here:

* **The newest bucket is still open.** A 15-minute bucket returned at 17:20 is
  five minutes' worth and will come back larger. Waiting for it to close would
  step the sensor every quarter hour; counting its growth each poll keeps it
  moving, at the cost of having to remember what was already counted.
* **Buckets can be revisited, and can be re-cut.** A backfill at hourly
  resolution and a live poll at 15-minutely describe the same time twice. Only
  one of them may be counted, and which is settled by arrival order — see
  `EnergyLedger.apply`.

The one figure SPAN does not meter at all — the panel's overhead — is integrated
from its power instead; see `EnergyAccumulator`.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only; see the module docstring
    from .span_client.models import EnergySample


@dataclass
class _Entry:
    """One key's total, and the bucket the total was last advanced by.

    `last_start_ms is None` means the key has a total but no mark yet — a
    restored total waiting to be tied to a bucket — so the next batch sets the
    mark without counting anything into it.
    """

    total_kwh: float = 0.0
    last_start_ms: int | None = None
    last_end_ms: int | None = None
    counted_kwh: float = 0.0


class EnergyLedger:
    """Running kWh per property key, advanced by metered intervals.

    Every total is `total_increasing` as far as Home Assistant is concerned, so
    the one thing this must never do is go backwards or count an interval twice.
    Three rules do that work, applied per key to buckets sorted oldest first:

    * A bucket with **the same bounds as the last one counted** is the open
      interval growing. Only the growth is added, and only if it is positive: a
      figure the server revises down is left alone rather than subtracted.
    * A bucket **starting at or after the last one ended** is new time. It is
      added whole and becomes the new mark.
    * Anything else **overlaps** time already accounted for — a coarse bucket
      arriving alongside fine ones, or a re-cut boundary — and is ignored.

    A key's first appearance only sets the mark; its buckets are not counted.
    The window a poll asks for is hours wide, and counting all of it would book
    hours of energy in the instant an entity appears. What the sensor is for is
    what happens from then on.
    """

    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}
        # Keys whose total came from storage, and keys already adopted this run.
        # Both are closed to `adopt`, which may only ever seed a total.
        self._sealed: set[str] = set()
        # Whether a batch has been applied since the last load. Until then the
        # totals stand where the previous run stopped polling.
        self._current = False

    # --- reading -----------------------------------------------------------

    def total(self, key: str) -> float | None:
        """The running total for `key`, or None if it has never been seen."""
        entry = self._entries.get(key)
        return None if entry is None else entry.total_kwh

    @property
    def is_current(self) -> bool:
        """False from a load until the first batch: the totals may be behind.

        That batch makes up the whole gap at once. Anything that counts the
        ledger's growth must not take its starting mark before it, or the gap
        is counted as new energy.
        """
        return self._current

    @property
    def covered_through_ms(self) -> int:
        """The end of the newest interval counted, across all keys.

        This is the poll cursor: everything before it has been accounted for,
        and the gap between it and now is what a restart has to make up. The
        newest rather than the oldest, because a circuit that draws nothing
        reports no buckets at all and would otherwise hold the cursor back
        forever.
        """
        ends = [e.last_end_ms for e in self._entries.values() if e.last_end_ms is not None]
        return max(ends) if ends else 0

    # --- writing -----------------------------------------------------------

    def adopt(self, key: str, total_kwh: float) -> bool:
        """Seed a key's total from elsewhere, once, before it is ever metered.

        This is how an upgrade from the locally integrated energy keeps its
        history: the entity restores the total it had and hands it over here, and
        measured intervals carry on from there. Rebasing onto SPAN's lifetime
        figure instead would book the difference — hundreds of kWh — as an hour's
        consumption on the Energy dashboard.

        Ignored once the key has a stored or adopted total, so re-adding an
        entity cannot rewind it.
        """
        if key in self._sealed or key in self._entries:
            return False
        self._sealed.add(key)
        self._entries[key] = _Entry(total_kwh=total_kwh)
        return True

    def apply(self, samples: Iterable[EnergySample]) -> bool:
        """Fold a batch of metered intervals in. True if any total moved.

        Order within the batch does not matter — buckets are sorted per key — but
        order *between* batches does: supply the coarse backfill before the fine
        live window, since whichever arrives first claims the time.
        """
        grouped: dict[str, list[EnergySample]] = {}
        for sample in samples:
            grouped.setdefault(sample.key, []).append(sample)

        if grouped:
            self._current = True

        changed = False
        for key, group in grouped.items():
            group.sort(key=lambda s: (s.start_ms, s.end_ms))
            entry = self._entries.setdefault(key, _Entry())
            if entry.last_start_ms is None:
                newest = group[-1]
                entry.last_start_ms = newest.start_ms
                entry.last_end_ms = newest.end_ms
                entry.counted_kwh = newest.kwh
                changed = True
                continue
            for sample in group:
                changed |= self._advance(entry, sample)
        return changed

    def _advance(self, entry: _Entry, sample: EnergySample) -> bool:
        """Apply one bucket to one entry under the rules in the class docstring."""
        if sample.start_ms == entry.last_start_ms and sample.end_ms == entry.last_end_ms:
            growth = sample.kwh - entry.counted_kwh
            if growth <= 0:
                return False
            entry.counted_kwh = sample.kwh
            entry.total_kwh += growth
            return True

        if entry.last_end_ms is not None and sample.start_ms >= entry.last_end_ms:
            entry.last_start_ms = sample.start_ms
            entry.last_end_ms = sample.end_ms
            entry.counted_kwh = sample.kwh
            if sample.kwh <= 0:
                # An idle interval still moves the mark; there is just nothing
                # to add. Leaving the mark behind would re-count it later.
                return False
            entry.total_kwh += sample.kwh
            return True

        return False

    # --- persistence -------------------------------------------------------

    def as_dict(self) -> dict[str, dict[str, Any]]:
        """A JSON-safe snapshot, for the config entry's store."""
        return {
            key: {
                "total": entry.total_kwh,
                "start": entry.last_start_ms,
                "end": entry.last_end_ms,
                "counted": entry.counted_kwh,
            }
            for key, entry in self._entries.items()
        }

    def load(self, stored: Mapping[str, Any] | None) -> None:
        """Restore a snapshot written by `as_dict`, discarding unreadable keys.

        Everything restored is sealed against `adopt`: a stored total is the
        authoritative one, and an entity restoring its pre-measurement value
        must not overwrite it.
        """
        self._current = False
        if not stored:
            return
        for key, raw in stored.items():
            if not isinstance(raw, Mapping):
                continue
            try:
                entry = _Entry(
                    total_kwh=float(raw["total"]),
                    last_start_ms=_opt_int(raw.get("start")),
                    last_end_ms=_opt_int(raw.get("end")),
                    counted_kwh=float(raw.get("counted", 0.0)),
                )
            except (KeyError, TypeError, ValueError):
                continue
            self._entries[key] = entry
            self._sealed.add(key)


def _opt_int(value: Any) -> int | None:
    return None if value is None else int(value)


# Watt-seconds per kilowatt-hour.
_WS_PER_KWH = 3_600_000.0


class EnergyAccumulator:
    """A trapezoidal sum over power samples, in kWh, for what SPAN does not meter.

    Everything SPAN meters goes through the ledger above. This is for a figure
    that exists only on this side — the panel's overhead, which is a difference
    between meters and has no interval in the history RPC to read back — so its
    energy can only be the integral of its power.

    Two rules make the result safe to publish as a `total_increasing` sensor:

    * **Only the positive part of each sample counts.** Such a sensor going down
      reads as a meter reset, so nothing here may subtract.
    * **Gaps longer than `max_gap_seconds` are not bridged.** A sample arriving
      after a long silence only re-establishes the baseline. A stalled stream is
      precisely where a trapezoid is least trustworthy, and a fabricated step in
      long-term statistics is worse than a flat spot — a reader can see through
      the second and not the first.
    """

    def __init__(self, max_gap_seconds: float, total_kwh: float = 0.0) -> None:
        self.max_gap_seconds = max_gap_seconds
        self.total_kwh = total_kwh
        self._last_power_w: float | None = None
        self._last_timestamp: float | None = None

    def add(self, power_w: float, timestamp: float) -> float | None:
        """Fold one sample in, advancing the total by the interval it closes.

        Returns the length in seconds of a gap it refused to bridge, so a caller
        can account for the time some other way; None otherwise, including a gap
        of exactly `max_gap_seconds`, which is bridged.
        """
        previous_power, previous_timestamp = self._last_power_w, self._last_timestamp
        if previous_timestamp is not None and timestamp <= previous_timestamp:
            # A repeated or out-of-order stamp. The coordinator wakes its
            # entities for reasons other than a new frame — a relay command, a
            # liveness change — so the same sample being offered twice is
            # routine, and it must neither add energy nor move the baseline.
            return None
        self._last_power_w, self._last_timestamp = power_w, timestamp

        if previous_power is None or previous_timestamp is None:
            return None
        elapsed = timestamp - previous_timestamp
        if elapsed > self.max_gap_seconds:
            return elapsed
        average_w = (max(previous_power, 0.0) + max(power_w, 0.0)) / 2.0
        self.total_kwh += average_w * elapsed / _WS_PER_KWH
        return None

    def interrupt(self) -> None:
        """Break the run: the next sample only re-establishes the baseline.

        For a reading that went missing. Bridging across it would credit the
        missing stretch with the average of the samples either side.
        """
        self._last_power_w = None
        self._last_timestamp = None


class IntegratedRun:
    """An `EnergyAccumulator` fed readings that can go missing.

    A missing reading (None) breaks the run, so nothing is credited across it.
    A break longer than `max_gap_seconds`, or a long silence between readings, is
    reported by `sample` as a gap, measured from the last reading integrated, so
    a caller can record it whichever way it arose.
    """

    def __init__(self, max_gap_seconds: float, total_kwh: float = 0.0) -> None:
        self._accumulator = EnergyAccumulator(max_gap_seconds, total_kwh)
        self._last_good: float | None = None

    @property
    def total_kwh(self) -> float:
        return self._accumulator.total_kwh

    @total_kwh.setter
    def total_kwh(self, value: float) -> None:
        self._accumulator.total_kwh = value

    def sample(self, power_w: float | None, timestamp: float) -> tuple[bool, float | None]:
        """Offer one reading. Returns (taken, gap seconds or None).

        `taken` is False for a missing reading and for a stamp no newer than the
        last one taken (the same sample offered again).
        """
        if power_w is None:
            self._accumulator.interrupt()
            return False, None
        previous = self._last_good
        if previous is not None and timestamp <= previous:
            return False, None
        gap = self._accumulator.add(power_w, timestamp)
        self._last_good = timestamp
        if gap is None and previous is not None:
            elapsed = timestamp - previous
            if elapsed > self._accumulator.max_gap_seconds:
                gap = elapsed  # the run was broken by missing readings for this long
        return True, gap


class SourcedRun(IntegratedRun):
    """An `IntegratedRun` whose readings come from one source at a time.

    A change of source breaks the run as a missing reading would: the stretch
    either side of a failover is not one measurement, and the time the switch
    took (detection, reconnection) is a dead stretch no trapezoid may span. The
    first reading from the new source only re-establishes the baseline; a break
    longer than `max_gap_seconds` is reported as a gap as usual.
    """

    def __init__(self, max_gap_seconds: float, total_kwh: float = 0.0) -> None:
        super().__init__(max_gap_seconds, total_kwh)
        self._source: object | None = None

    def sample_from(
        self, source: object, power_w: float | None, timestamp: float
    ) -> tuple[bool, float | None]:
        """Offer one reading from `source`. Returns (taken, gap seconds or None)."""
        if self._source is not None and source != self._source:
            self.sample(None, timestamp)
        self._source = source
        return self.sample(power_w, timestamp)


def pick_restored(cache_total: float | None, recorded_state: Any) -> float:
    """The total to resume from: the larger of the restore cache and the recorder.

    The restore cache is saved every 15 minutes and on a clean stop, so after a
    crash the recorder can hold a later, larger total; a `total_increasing`
    sensor must not go back to the cache's. Either may be missing, and the
    recorder's state may be `unknown`, `unavailable` or otherwise not a number;
    anything that is not a finite, non-negative number is ignored. 0.0 when
    neither has one.
    """
    candidates = [0.0]
    for raw in (cache_total, recorded_state):
        if isinstance(raw, bool) or raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value >= 0.0:
            candidates.append(value)
    return max(candidates)
