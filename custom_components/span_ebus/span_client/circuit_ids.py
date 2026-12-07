"""Following a circuit when the panel gives it a new node id.

A panel can renumber its circuit nodes (new firmware, re-provisioning): the id
`circuit-4` becomes `xc-2606-3ff9r-ed53a07659f05c4a-1-16-4`. Entities are keyed
by that id, so the new ids would get brand-new entities and strand the old ones,
with their history and their Energy dashboard entries. The circuit number is the
trailing integer of both forms, which is what ties an old id to its new one.

Pure functions only: the registry and the recorder are the caller's.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_NUMBER = re.compile(r"(\d+)$")


def circuit_number(circuit_id: str) -> int | None:
    """The trailing integer of a circuit id, or None when it has none."""
    found = _NUMBER.search(circuit_id)
    return int(found.group(1)) if found else None


def split_uid(panel_key: str, unique_id: str, cls: str = "circuit") -> tuple[str, str] | None:
    """(device id, row key) of a `{panel_key}_{cls}/{id}/{key}` unique id."""
    prefix = f"{panel_key}_{cls}/"
    if not unique_id.startswith(prefix):
        return None
    circuit_id, sep, key = unique_id[len(prefix) :].partition("/")
    if not sep or not circuit_id or not key:
        return None
    return circuit_id, key


def plan_remap(
    panel_key: str, unique_ids: Iterable[str], live_ids: Iterable[str]
) -> dict[str, str]:
    """Old circuit id -> new circuit id, for ids the registry knows and the panel
    no longer lists, where exactly one live id carries the same circuit number.

    Anything ambiguous (two live ids, two stale ids with one number, no number)
    is left alone: a wrong pairing would put one breaker's history on another.
    """
    live = set(live_ids)
    stale = {
        parts[0]
        for uid in unique_ids
        if (parts := split_uid(panel_key, uid)) is not None and parts[0] not in live
    }
    live_by_number: dict[int, list[str]] = {}
    for circuit_id in sorted(live):
        number = circuit_number(circuit_id)
        if number is not None:
            live_by_number.setdefault(number, []).append(circuit_id)
    stale_by_number: dict[int, list[str]] = {}
    for circuit_id in sorted(stale):
        number = circuit_number(circuit_id)
        if number is not None:
            stale_by_number.setdefault(number, []).append(circuit_id)
    out: dict[str, str] = {}
    for number, olds in stale_by_number.items():
        news = live_by_number.get(number, [])
        if len(olds) == 1 and len(news) == 1:
            out[olds[0]] = news[0]
    return out


def remap_uid(
    panel_key: str, unique_id: str, remap: Mapping[str, str], cls: str = "circuit"
) -> str | None:
    """The unique id with its device id swapped, or None if it isn't remapped."""
    parts = split_uid(panel_key, unique_id, cls)
    if parts is None or parts[0] not in remap:
        return None
    return f"{panel_key}_{cls}/{remap[parts[0]]}/{parts[1]}"


_LUGS_SUFFIX = {"up": "UPSTREAM", "dn": "DOWNSTREAM", "down": "DOWNSTREAM"}


def plan_lugs_remap(
    panel_key: str, unique_ids: Iterable[str], live: Mapping[str, str | None]
) -> dict[str, str]:
    """Old lugs id (`...-lugs-up`, `...-lugs-dn`) -> the live lugs id of the same
    direction, when exactly one stale and one live id have it. `live` maps each
    live lugs id to its direction.
    """
    stale: dict[str, list[str]] = {}
    for uid in unique_ids:
        parts = split_uid(panel_key, uid, "lugs")
        if parts is None or parts[0] in live:
            continue
        direction = _LUGS_SUFFIX.get(parts[0].rsplit("-", 1)[-1])
        if direction is not None and parts[0] not in stale.setdefault(direction, []):
            stale[direction].append(parts[0])
    out: dict[str, str] = {}
    for direction, olds in stale.items():
        news = [lugs_id for lugs_id, found in live.items() if found == direction]
        if len(olds) == 1 and len(news) == 1:
            out[olds[0]] = news[0]
    return out


def remap_ids(values: Sequence[Any], remap: Mapping[str, str]) -> list[Any]:
    """A saved list of circuit ids with the renumbered ones swapped, no repeats."""
    out: list[Any] = []
    for value in values:
        swapped = remap.get(value, value) if isinstance(value, str) else value
        if swapped not in out:
            out.append(swapped)
    return out


@dataclass(frozen=True, slots=True)
class Row:
    """One statistics row, as the recorder's import takes it."""

    start: Any  # datetime, kept as the caller gave it
    state: float | None = None
    sum: float | None = None
    mean: float | None = None
    min: float | None = None
    max: float | None = None
    last_reset: Any = None


def merge_rows(old: Sequence[Row], new: Sequence[Row]) -> list[Row]:
    """The rows to import under the old statistic: `new` carried onto `old`.

    Energy rows (those with a sum) continue the old sum: the register runs on
    across the renumbering, so the new series starts from the old last sum plus
    whatever the register gained in between (never negative). Their `state` is
    the register's own and is kept. Means, minimums and maximums are copied.

    Rows of `new` at or before the old series' last row are left out, so the
    import never rewrites history the old entity already holds, and a repeat
    run adds nothing it didn't already add: the result is the same each time.
    """
    last_old = old[-1] if old else None
    cutoff = last_old.start if last_old is not None else None
    carry = [row for row in new if cutoff is None or row.start > cutoff]
    first_sum = next((row for row in new if row.sum is not None), None)
    offset = 0.0
    if first_sum is not None and last_old is not None and last_old.sum is not None:
        gap = 0.0
        if first_sum.state is not None and last_old.state is not None:
            gap = max(0.0, first_sum.state - last_old.state)
        offset = last_old.sum + gap - first_sum.sum  # type: ignore[operator]
    elif first_sum is not None and last_old is None:
        offset = 0.0
    out: list[Row] = []
    for row in carry:
        if row.sum is None:
            out.append(row)
        else:
            out.append(
                Row(
                    row.start,
                    row.state,
                    row.sum + offset,
                    row.mean,
                    row.min,
                    row.max,
                    row.last_reset,
                )
            )
    return out
