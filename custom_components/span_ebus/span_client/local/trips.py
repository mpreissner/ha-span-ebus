"""Breaker trip monitor: which circuits to watch, and when one lost its load.

The panel publishes no trip or fault reading, and a tripped breaker leaves the
SPAN relay CLOSED, so a trip is inferred: a circuit that was drawing power reads
about zero and stays there. Pure logic; `trip_monitor` supplies the clock, the
readings, the statistics and the notifications.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .homie import DeviceState
from .model import CircuitFacts, Role, Snapshot, circuit_label

# Config-entry option keys, set by the "Breaker trip monitor" options step.
ENABLED = "trip_monitor"
TARGETS = "trip_targets"
HOLD = "trip_hold"
ALWAYS = "trip_always"
NEVER = "trip_never"
CRITICAL = "trip_critical"

# What the options form offers for each circuit.
MODE_OFF = "off"
MODE_ON = "on"
MODE_CRITICAL = "critical"
MODES = (MODE_OFF, MODE_ON, MODE_CRITICAL)

DEFAULT_HOLD = 10
MIN_HOLD = 5
MAX_HOLD = 300

ZERO_W = 1.0  # below this a circuit is drawing nothing
IDLE_FLOOR_W = 3.0  # typical idle needed to qualify; ~1 W idlers flicker
MAX_ZERO_SHARE = 0.02  # outages, restarts and past trips
MIN_HOURS = 168
HISTORY_DAYS = 90
RESTORE_HOLD_S = 10.0
FRESH_S = 3.0  # an alert opens only on a panel heard from this recently
GROUP_S = 5.0  # alerts this close together share a message

# A saved notification target: which kind of notifier, then which one.
ACTION_PREFIX = "action:"  # a notify.<name> action
ENTITY_PREFIX = "entity:"  # a notify entity, sent through notify.send_message
# The companion app's actions, the only ones given the critical settings: another
# notifier may reject data it doesn't know, and an entity takes none.
APP_ACTION_PREFIX = "mobile_app_"


class Reason(StrEnum):
    """Why a circuit is or isn't monitored."""

    QUALIFIES = "qualifies"
    ALWAYS = "always"
    SUGGESTED = "suggested"  # rarely zero but under the floor: the user's call
    OPEN_ALERT = "open_alert"
    LEARNING = "learning"
    IDLE_TOO_LOW = "idle_too_low"
    OFTEN_ZERO = "often_zero"
    NO_HISTORY = "no_history"
    EXCLUDED = "excluded"


_MONITORED = frozenset({Reason.QUALIFIES, Reason.ALWAYS, Reason.OPEN_ALERT})


@dataclass(frozen=True, slots=True)
class Verdict:
    reason: Reason
    idle_w: float | None = None

    @property
    def monitored(self) -> bool:
        return self.reason in _MONITORED


def candidates(snapshot: Snapshot) -> dict[str, CircuitFacts]:
    """Circuits a breaker feeds a load through: no producers, storage or remote CTs."""
    return {
        device_id: circuit
        for device_id, circuit in snapshot.circuits.items()
        if circuit.role is Role.LOAD and not circuit.is_remote_ct
    }


def qualify(hourly_mins: Sequence[float] | None) -> Verdict:
    """Judge a circuit on its hourly minimum power. None: it has no history to read."""
    if hourly_mins is None:
        return Verdict(Reason.NO_HISTORY)
    if len(hourly_mins) < MIN_HOURS:
        return Verdict(Reason.LEARNING)
    ordered = sorted(hourly_mins)
    idle = round(ordered[len(ordered) // 2], 1)
    often_zero = sum(low < ZERO_W for low in ordered) / len(ordered) > MAX_ZERO_SHARE
    if idle < IDLE_FLOOR_W:
        suggest = idle >= ZERO_W and not often_zero
        return Verdict(Reason.SUGGESTED if suggest else Reason.IDLE_TOO_LOW, idle)
    if often_zero:
        return Verdict(Reason.OFTEN_ZERO, idle)
    return Verdict(Reason.QUALIFIES, idle)


def choose(
    circuit_ids: Iterable[str],
    history: Mapping[str, Sequence[float] | None],
    *,
    always: Collection[str] = (),
    never: Collection[str] = (),
    open_alerts: Mapping[str, Alert] | None = None,
) -> dict[str, Verdict]:
    """A verdict per circuit. Never wins over everything; an open alert keeps its
    circuit monitored whatever its history now says.
    """
    open_alerts = open_alerts or {}
    out: dict[str, Verdict] = {}
    for device_id in circuit_ids:
        judged = qualify(history.get(device_id))
        if device_id in never:
            judged = Verdict(Reason.EXCLUDED, judged.idle_w)
        elif device_id in open_alerts:
            judged = Verdict(Reason.OPEN_ALERT, open_alerts[device_id].idle_w)
        elif device_id in always:
            judged = Verdict(Reason.ALWAYS, judged.idle_w)
        out[device_id] = judged
    return out


@dataclass(frozen=True, slots=True)
class Reading:
    """What a circuit shows now. `power` is None unless it can be trusted: local,
    live, and the circuit ready. `closed` is False only for a relay not CLOSED.
    """

    power: float | None
    closed: bool = True


def reading(circuit: CircuitFacts | None, *, local: bool) -> Reading:
    if circuit is None or not local or circuit.state is not DeviceState.READY:
        return Reading(None)
    return Reading(circuit.power, closed=circuit.relay in (None, "CLOSED"))


@dataclass(frozen=True, slots=True)
class Alert:
    since: float  # epoch seconds the circuit first read zero
    idle_w: float | None = None


@dataclass(slots=True)
class _Watch:
    armed: bool = False  # seen drawing power, with nothing since to explain a zero
    zero_since: float | None = None  # monotonic
    zero_wall: float = 0.0
    back_since: float | None = None  # monotonic


class TripTracker:
    """The alerts open now, and each circuit's progress toward opening or clearing."""

    def __init__(self, hold: float, alerts: Mapping[str, Alert] | None = None) -> None:
        self._hold = hold
        self.alerts: dict[str, Alert] = dict(alerts or {})
        self._watches: dict[str, _Watch] = {}

    def update(
        self,
        readings: Mapping[str, Reading],
        verdicts: Mapping[str, Verdict],
        *,
        now: float,
        wall: float,
        fresh: bool,
    ) -> tuple[list[str], list[str]]:
        """Advance every monitored circuit. Returns (opened, cleared) ids.

        `now` is monotonic and times the holds; `wall` is only recorded. `fresh`
        says the panel was heard from lately: without it nothing opens, so a
        stalled broker can't turn one zero into an alert.
        """
        opened: list[str] = []
        cleared: list[str] = []
        monitored = {device_id for device_id, v in verdicts.items() if v.monitored}
        for device_id in [d for d in self._watches if d not in monitored]:
            del self._watches[device_id]
        for device_id in monitored:
            watch = self._watches.setdefault(device_id, _Watch())
            seen = readings.get(device_id, Reading(None))
            drawing = seen.power is not None and abs(seen.power) >= ZERO_W
            if device_id in self.alerts:
                if not drawing:
                    watch.back_since = None
                    continue
                if watch.back_since is None:
                    watch.back_since = now
                if now - watch.back_since >= RESTORE_HOLD_S:
                    del self.alerts[device_id]
                    self._watches[device_id] = _Watch(armed=seen.closed)
                    cleared.append(device_id)
                continue
            if seen.power is None or not seen.closed:
                watch.armed, watch.zero_since = False, None
            elif drawing:
                watch.armed, watch.zero_since = True, None
            elif watch.armed:
                if watch.zero_since is None:
                    watch.zero_since, watch.zero_wall = now, wall
                if fresh and now - watch.zero_since >= self._hold:
                    self.alerts[device_id] = Alert(watch.zero_wall, verdicts[device_id].idle_w)
                    self._watches[device_id] = _Watch()
                    opened.append(device_id)
        return sorted(opened), sorted(cleared)

    def drop(self, device_ids: Collection[str]) -> bool:
        """Forget these circuits' alerts without calling them cleared."""
        gone = [device_id for device_id in self.alerts if device_id in device_ids]
        for device_id in gone:
            del self.alerts[device_id]
        return bool(gone)


def alerts_to_store(alerts: Mapping[str, Alert]) -> dict[str, Any]:
    return {"alerts": {d: {"since": a.since, "idle_w": a.idle_w} for d, a in alerts.items()}}


def alerts_from_store(data: Any) -> dict[str, Alert]:
    stored = data.get("alerts") if isinstance(data, Mapping) else None
    out: dict[str, Alert] = {}
    for device_id, item in stored.items() if isinstance(stored, Mapping) else ():
        if isinstance(item, Mapping) and isinstance(item.get("since"), int | float):
            idle = item.get("idle_w")
            out[device_id] = Alert(
                float(item["since"]), float(idle) if isinstance(idle, int | float) else None
            )
    return out


def hold_seconds(options: Mapping[str, Any]) -> int:
    value = options.get(HOLD, DEFAULT_HOLD)
    if not isinstance(value, int | float) or isinstance(value, bool):
        return DEFAULT_HOLD
    return int(min(MAX_HOLD, max(MIN_HOLD, value)))


def message(
    texts: Mapping[str, str], *, opened: bool, names: Sequence[str], time: str = ""
) -> tuple[str, str]:
    """(title, message) for one group of alerts that opened or cleared."""
    if not opened:
        return texts["restored_title"], texts["restored"].format(circuits=", ".join(names))
    if len(names) == 1:
        return texts["trip_title"], texts["trip"].format(circuit=names[0], time=time)
    return texts["trips_title"], texts["trips"].format(
        count=len(names), circuits=", ".join(names), time=time
    )


# English, used where a translation is missing. strings.json carries the same.
MESSAGES: dict[str, str] = {
    "trip_title": "Possible breaker trip",
    "trip": "{circuit} lost its load at {time}. Check the breaker.",
    "trips_title": "Possible breaker trips",
    "trips": "{count} circuits lost their load at {time}: {circuits}.",
    "restored_title": "Circuit restored",
    "restored": "{circuits}: power is back.",
}


# English for the options form's circuit list. strings.json carries the same.
NOTES: dict[str, str] = {
    "summary": "Circuits selected for monitoring: {enabled} of {total}.",
    "unavailable": "Power history couldn't be read, so only your saved settings are preselected.",
    "suggested": "suggested, idles about {watts} W",
    "learning": "still learning",
    "idle_too_low": "idle load too low",
    "often_zero": "often off",
    "no_history": "no history",
}


def _critical_data() -> dict[str, Any]:
    """Sound through silent mode. iOS reads `push`; Android reads the rest."""
    return {
        "push": {"sound": {"name": "default", "critical": 1, "volume": 1.0}},
        "ttl": 0,
        "priority": "high",
        "channel": "alarm_stream",
    }


def service_call(
    target: str, title: str, body: str, *, critical: bool = False
) -> tuple[str, dict[str, Any]]:
    """The `notify` action and its data that send a message to a saved target."""
    data: dict[str, Any] = {"title": title, "message": body}
    if target.startswith(ENTITY_PREFIX):
        return "send_message", {**data, "entity_id": target.removeprefix(ENTITY_PREFIX)}
    action = target.removeprefix(ACTION_PREFIX)
    if critical and action.startswith(APP_ACTION_PREFIX):
        data["data"] = _critical_data()
    return action, data


def target_choices(
    actions: Iterable[str], entities: Mapping[str, str], saved: Iterable[str]
) -> dict[str, str]:
    """Saved value -> label for the notification picker. `entities` is entity id ->
    name. A saved target that is missing now stays listed, so saving keeps it.
    """
    out = {
        f"{ACTION_PREFIX}{name}": f"notify.{name}"
        for name in sorted(actions)
        if name != "send_message"  # needs a notify entity: those are listed below
    }
    for entity_id, name in sorted(entities.items()):
        out[f"{ENTITY_PREFIX}{entity_id}"] = f"{name} ({entity_id})"
    for value in saved:
        out.setdefault(value, value.partition(":")[2] or value)
    return out


def circuit_choices(snapshot: Snapshot) -> dict[str, str]:
    """Circuit id -> label for the circuit list, in breaker order."""
    circuits = candidates(snapshot)
    ordered = sorted(
        circuits.values(), key=lambda c: (c.spaces[0] if c.spaces else 999, circuit_label(c))
    )
    out = {}
    for circuit in ordered:
        spaces = "/".join(str(space) for space in circuit.spaces or ())
        label = circuit_label(circuit)
        out[circuit.device_id] = f"{label} ({spaces})" if spaces and circuit.name else label
    return out


def circuit_modes(
    circuit_ids: Iterable[str],
    judged: Mapping[str, Verdict] | None,
    options: Mapping[str, Any],
) -> dict[str, str]:
    """What the form preselects: the saved setting, else what the history says.
    `judged` is the history's own verdicts, None when it couldn't be read.
    """
    out = {}
    for device_id in circuit_ids:
        verdict = (judged or {}).get(device_id)
        if device_id in options.get(NEVER, ()):
            out[device_id] = MODE_OFF
        elif device_id in options.get(CRITICAL, ()):
            out[device_id] = MODE_CRITICAL
        elif device_id in options.get(ALWAYS, ()) or (
            verdict is not None and verdict.reason is Reason.QUALIFIES
        ):
            out[device_id] = MODE_ON
        else:
            out[device_id] = MODE_OFF
    return out


def circuit_fields(
    texts: Mapping[str, str],
    names: Mapping[str, str],
    judged: Mapping[str, Verdict] | None,
) -> dict[str, str]:
    """Form field -> circuit id. A field's name is what the form shows, so it is
    the circuit's label, with why the history wouldn't enable it.
    """
    out: dict[str, str] = {}
    for device_id, name in names.items():
        verdict = (judged or {}).get(device_id)
        label = name
        if verdict is not None and verdict.reason is not Reason.QUALIFIES:
            watts = "" if verdict.idle_w is None else f"{verdict.idle_w:g}"
            label = f"{name} — {texts[verdict.reason.value].format(watts=watts)}"
        field, number = label, 1
        while field in out:
            number += 1
            field = f"{label} #{number}"
        out[field] = device_id
    return out


def circuits_note(
    texts: Mapping[str, str],
    judged: Mapping[str, Verdict] | None,
    modes: Mapping[str, str],
) -> str:
    if judged is None:
        return texts["unavailable"]
    enabled = sum(mode != MODE_OFF for mode in modes.values())
    return texts["summary"].format(enabled=enabled, total=len(modes))


def options_from_circuits(
    options: Mapping[str, Any],
    chosen: Mapping[str, str],
    shown: Mapping[str, str],
    judged: Mapping[str, Verdict] | None,
) -> dict[str, Any]:
    """Save the circuit list. Enabled and critical are kept as chosen. Disabled is
    recorded only where it turns something off, so a circuit the user never changed
    is still picked up once its history qualifies. Circuits not listed are kept.
    """
    always, never, critical = (
        set(options.get(key, ())) - set(chosen) for key in (ALWAYS, NEVER, CRITICAL)
    )
    for device_id, mode in chosen.items():
        verdict = (judged or {}).get(device_id)
        if mode != MODE_OFF:
            always.add(device_id)
            if mode == MODE_CRITICAL:
                critical.add(device_id)
        elif (
            shown.get(device_id, MODE_OFF) != MODE_OFF
            or device_id in options.get(NEVER, ())
            or (verdict is not None and verdict.reason is Reason.QUALIFIES)
        ):
            never.add(device_id)
    return {**options, ALWAYS: sorted(always), NEVER: sorted(never), CRITICAL: sorted(critical)}


def options_from_form(options: Mapping[str, Any], user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Save the monitor's own settings; the circuit lists are left as they are."""
    out = dict(options)
    out[ENABLED] = bool(user_input.get(ENABLED, False))
    out[HOLD] = hold_seconds(user_input)
    out[TARGETS] = list(user_input.get(TARGETS, []))
    return out
