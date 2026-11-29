"""The breaker trip monitor's rules, on synthetic readings."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from span_client.local import model, trips
from span_client.local.homie import DeviceState

from tests.test_local_model_synthetic import CIRCUIT, _relay_tree, snap

ROOT = Path(__file__).parents[1] / "custom_components" / "span_ebus"
ID = "circuit-a"
WATCHED = {ID: trips.Verdict(trips.Reason.QUALIFIES, 27.0)}


class Clock:
    """Feeds a tracker one reading a second."""

    def __init__(self, tracker: trips.TripTracker, verdicts=WATCHED) -> None:
        self.tracker = tracker
        self.verdicts = verdicts
        self.now = 0
        self.opened: list[tuple[int, str]] = []
        self.cleared: list[tuple[int, str]] = []

    def run(self, power, seconds=1, *, closed=True, fresh=True):
        for _ in range(seconds):
            self.now += 1
            opened, cleared = self.tracker.update(
                {ID: trips.Reading(power, closed)},
                self.verdicts,
                now=self.now,
                wall=1000 + self.now,
                fresh=fresh,
            )
            self.opened += [(self.now, d) for d in opened]
            self.cleared += [(self.now, d) for d in cleared]
        return self


def clock(hold=10, **kwargs) -> Clock:
    return Clock(trips.TripTracker(hold, **kwargs))


# --- which circuits --------------------------------------------------------


@pytest.mark.parametrize(
    ("mins", "reason"),
    [
        (None, trips.Reason.NO_HISTORY),
        ([27.0] * 167, trips.Reason.LEARNING),
        ([27.0] * 168, trips.Reason.QUALIFIES),
        ([3.0] * 200, trips.Reason.QUALIFIES),
        ([2.9] * 200, trips.Reason.SUGGESTED),
        ([1.0] * 200, trips.Reason.SUGGESTED),
        ([0.9] * 200, trips.Reason.IDLE_TOO_LOW),
        ([0.0] * 5 + [2.0] * 195, trips.Reason.IDLE_TOO_LOW),
        ([-1.3] * 200, trips.Reason.IDLE_TOO_LOW),  # swings below zero
        ([0.0] * 4 + [27.0] * 196, trips.Reason.QUALIFIES),
        ([0.0] * 5 + [27.0] * 195, trips.Reason.OFTEN_ZERO),
    ],
)
def test_qualification(mins, reason):
    assert trips.qualify(mins).reason is reason


def test_overrides_and_open_alerts():
    history = {"a": [27.0] * 200, "b": [0.0] * 200, "c": [27.0] * 200}
    verdicts = trips.choose(
        ["a", "b", "c", "d"],
        history,
        always=["b", "c"],
        never=["c"],
        open_alerts={"d": trips.Alert(1.0, 12.0)},
    )
    assert {k: v.reason for k, v in verdicts.items()} == {
        "a": trips.Reason.QUALIFIES,
        "b": trips.Reason.ALWAYS,
        "c": trips.Reason.EXCLUDED,
        "d": trips.Reason.OPEN_ALERT,
    }
    assert [v.monitored for v in verdicts.values()] == [True, True, False, True]
    assert verdicts["d"].idle_w == 12.0


def _judged():
    return trips.choose(
        ["steady", "low", "off", "new"],
        {"steady": [27.0] * 200, "low": [1.9] * 200, "off": [0.0] * 200, "new": [5.0]},
    )


NAMES = {"steady": "Den", "low": "Hall", "off": "Shed", "new": "Loft"}


def test_the_form_preselects_what_the_history_monitors():
    judged = _judged()
    modes = trips.circuit_modes(NAMES, judged, {})
    assert modes == {"steady": "on", "low": "off", "off": "off", "new": "off"}
    assert trips.circuits_note(trips.NOTES, judged, modes) == (
        "Circuits selected for monitoring: 1 of 4."
    )
    assert list(trips.circuit_fields(trips.NOTES, NAMES, judged)) == [
        "Den",
        "Hall — suggested, idles about 1.9 W",
        "Shed — idle load too low",
        "Loft — still learning",
    ]


def test_saved_settings_win_over_the_history():
    options = {trips.ALWAYS: ["low"], trips.NEVER: ["steady"], trips.CRITICAL: ["off", "steady"]}
    assert trips.circuit_modes(NAMES, _judged(), options) == {
        "steady": "off",  # never wins
        "low": "on",
        "off": "critical",
        "new": "off",
    }


def test_the_form_without_history():
    assert set(trips.circuit_modes(NAMES, None, {}).values()) == {"off"}
    assert list(trips.circuit_fields(trips.NOTES, NAMES, None)) == list(NAMES.values())
    assert trips.circuits_note(trips.NOTES, None, {}) == trips.NOTES["unavailable"]
    # Saving it untouched changes nothing about which circuits qualify later.
    shown = trips.circuit_modes(NAMES, None, {})
    saved = trips.options_from_circuits({}, shown, shown, None)
    assert saved == {trips.ALWAYS: [], trips.NEVER: [], trips.CRITICAL: []}


def test_circuits_with_the_same_label_get_their_own_field():
    fields = trips.circuit_fields(trips.NOTES, {"a": "Den", "b": "Den"}, None)
    assert fields == {"Den": "a", "Den #2": "b"}


def test_saving_untouched_keeps_what_was_preselected():
    judged = _judged()
    shown = trips.circuit_modes(NAMES, judged, {})
    saved = trips.options_from_circuits({}, shown, shown, judged)
    assert saved == {trips.ALWAYS: ["steady"], trips.NEVER: [], trips.CRITICAL: []}


def test_saving_changed_circuits():
    judged = _judged()
    shown = trips.circuit_modes(NAMES, judged, {})
    chosen = {"steady": "off", "low": "critical", "off": "on", "new": "off"}
    options = {trips.ENABLED: True, trips.ALWAYS: ["gone"], trips.CRITICAL: ["gone"]}
    saved = trips.options_from_circuits(options, chosen, shown, judged)
    assert saved == {
        trips.ENABLED: True,
        trips.ALWAYS: ["gone", "low", "off"],  # a circuit not listed is kept
        trips.NEVER: ["steady"],
        trips.CRITICAL: ["gone", "low"],
    }
    # Still disabled the next time, and turning a chosen circuit off is recorded.
    shown = trips.circuit_modes(NAMES, judged, saved)
    again = trips.options_from_circuits(saved, {**shown, "low": "off"}, shown, judged)
    assert again[trips.NEVER] == ["low", "steady"]
    assert again[trips.CRITICAL] == ["gone"]


def test_candidates_are_breaker_fed_loads():
    snapshot = snap(_relay_tree())
    circuit = snapshot.circuits[CIRCUIT]
    others = {
        "solar": replace(circuit, device_id="solar", role=model.Role.SOLAR),
        "ct": replace(circuit, device_id="ct", is_remote_ct=True),
    }
    snapshot = replace(
        snapshot, circuits={CIRCUIT: replace(circuit, role=model.Role.LOAD), **others}
    )
    assert list(trips.candidates(snapshot)) == [CIRCUIT]


# --- detection -------------------------------------------------------------


def test_a_trip_alerts_after_the_hold():
    run = clock().run(27.0, 30).run(0.0, 10)
    assert run.opened == []
    run.run(0.0)
    assert run.opened == [(41, ID)]
    assert run.tracker.alerts[ID] == trips.Alert(since=1031, idle_w=27.0)


def test_no_repeat_while_open():
    run = clock().run(27.0).run(0.0, 120)
    assert len(run.opened) == 1


def test_a_short_dip_does_not_alert():
    run = clock().run(27.0, 5).run(0.0, 9).run(27.0).run(0.0, 9)
    assert run.opened == []


def test_a_relay_opening_after_the_power_drop_does_not_alert():
    run = clock().run(27.0).run(0.0, 2).run(0.0, 30, closed=False).run(0.0, 30)
    assert run.opened == []


@pytest.mark.parametrize("closed", [True, False])
def test_unknown_power_disarms(closed):
    # Cloud fallback, reconnects and an unready circuit all read as unknown.
    run = clock().run(27.0).run(0.0, 5).run(None, closed=closed).run(0.0, 30)
    assert run.opened == []


def test_zero_from_the_start_does_not_alert():
    assert clock().run(0.0, 60).opened == []


def test_a_stalled_panel_opens_nothing():
    run = clock().run(27.0).run(0.0, 2).run(0.0, 60, fresh=False)
    assert run.opened == []


def test_clearing_needs_ten_seconds_of_power():
    run = clock().run(27.0).run(0.0, 11).run(27.0, 5).run(0.0).run(27.0, 10)
    assert run.cleared == []
    run.run(27.0)
    assert len(run.cleared) == 1 and not run.tracker.alerts


def test_a_cleared_circuit_can_trip_again():
    run = clock().run(27.0).run(0.0, 11).run(27.0, 11).run(0.0, 11)
    assert len(run.opened) == 2


def test_an_unmonitored_circuit_is_ignored():
    verdicts = {ID: trips.Verdict(trips.Reason.EXCLUDED)}
    run = Clock(trips.TripTracker(10), verdicts).run(27.0).run(0.0, 60)
    assert run.opened == []


def test_a_restored_alert_stays_until_power_returns():
    alerts = trips.alerts_from_store(
        json.loads(json.dumps(trips.alerts_to_store({ID: trips.Alert(5.0, 27.0)})))
    )
    assert alerts == {ID: trips.Alert(5.0, 27.0)}
    run = clock(alerts=alerts).run(0.0, 60)
    assert run.opened == [] and ID in run.tracker.alerts
    run.run(27.0, 11)
    assert len(run.cleared) == 1


@pytest.mark.parametrize("data", [None, [], {"alerts": []}, {"alerts": {ID: {"since": "x"}}}])
def test_a_bad_store_is_no_alerts(data):
    assert trips.alerts_from_store(data) == {}


def test_dropping_an_alert():
    tracker = trips.TripTracker(10, {ID: trips.Alert(1.0)})
    assert tracker.drop({ID}) and not tracker.alerts
    assert not tracker.drop({ID})


def test_reading_from_a_circuit():
    circuit = replace(
        snap(_relay_tree()).circuits[CIRCUIT], state=DeviceState.READY, power=5.0, relay="CLOSED"
    )
    assert trips.reading(circuit, local=True) == trips.Reading(5.0, True)
    assert trips.reading(replace(circuit, relay=None), local=True).closed
    assert not trips.reading(replace(circuit, relay="OPEN"), local=True).closed
    assert trips.reading(circuit, local=False).power is None
    assert trips.reading(None, local=True).power is None
    not_ready = replace(circuit, state=DeviceState.INIT)
    assert trips.reading(not_ready, local=True).power is None


# --- options and messages --------------------------------------------------


@pytest.mark.parametrize(
    ("value", "seconds"), [(None, 10), (True, 10), (1, 5), (42.0, 42), (999, 300)]
)
def test_hold_seconds(value, seconds):
    assert trips.hold_seconds({trips.HOLD: value}) == seconds


def test_options_from_form():
    out = trips.options_from_form(
        {"other": 1, trips.NEVER: ["x"]},
        {trips.ENABLED: True, trips.HOLD: 20.0, trips.TARGETS: ["action:phone"]},
    )
    assert out == {
        "other": 1,
        trips.ENABLED: True,
        trips.HOLD: 20,
        trips.TARGETS: ["action:phone"],
        trips.NEVER: ["x"],  # the circuit lists are the next step's
    }


def test_both_notifier_kinds_are_offered_and_a_missing_target_stays():
    choices = trips.target_choices(
        ["send_message", "mobile_app_phone"],
        {"notify.kitchen": "Kitchen"},
        ["action:gone", "entity:notify.gone"],
    )
    assert choices == {
        "action:mobile_app_phone": "notify.mobile_app_phone",
        "entity:notify.kitchen": "Kitchen (notify.kitchen)",
        "action:gone": "gone",
        "entity:notify.gone": "notify.gone",
    }


def test_each_notifier_kind_is_called_its_own_way():
    assert trips.service_call("action:phone", "T", "B") == ("phone", {"title": "T", "message": "B"})
    assert trips.service_call("entity:notify.kitchen", "T", "B") == (
        "send_message",
        {"title": "T", "message": "B", "entity_id": "notify.kitchen"},
    )


def test_a_critical_alert_breaks_through_on_the_companion_app():
    action, data = trips.service_call("action:mobile_app_phone", "T", "B", critical=True)
    assert action == "mobile_app_phone"
    assert data["data"] == {
        "push": {"sound": {"name": "default", "critical": 1, "volume": 1.0}},
        "ttl": 0,
        "priority": "high",
        "channel": "alarm_stream",
    }
    assert "data" not in trips.service_call("action:mobile_app_phone", "T", "B")[1]


@pytest.mark.parametrize("target", ["action:family", "entity:notify.mobile_app_phone"])
def test_other_notifiers_get_a_normal_message_when_critical(target):
    assert "data" not in trips.service_call(target, "T", "B", critical=True)[1]


def test_messages():
    texts = trips.MESSAGES
    assert trips.message(texts, opened=True, names=["Den"], time="07:15") == (
        "Possible breaker trip",
        "Den lost its load at 07:15. Check the breaker.",
    )
    assert trips.message(texts, opened=True, names=["Den", "Hall"], time="07:15") == (
        "Possible breaker trips",
        "2 circuits lost their load at 07:15: Den, Hall.",
    )
    assert trips.message(texts, opened=False, names=["Den"]) == (
        "Circuit restored",
        "Den: power is back.",
    )


@pytest.mark.parametrize("name", ["strings.json", "translations/en.json"])
def test_strings_match_the_code(name):
    strings = json.loads((ROOT / name).read_text())
    assert strings["selector"]["trip_message"]["options"] == trips.MESSAGES
    assert strings["selector"]["trip_note"]["options"] == trips.NOTES
    step = strings["options"]["step"]["trips"]
    assert set(step["data"]) == {trips.ENABLED, trips.TARGETS, trips.HOLD}
    assert "{note}" in strings["options"]["step"]["trip_circuits"]["description"]
    assert set(strings["selector"]["trip_mode"]["options"]) == set(trips.MODES)
    assert "trips_unavailable" in strings["options"]["abort"]
    assert strings["entity"]["sensor"]["monitored_circuits"]
    assert "{circuit}" in strings["entity"]["binary_sensor"]["possible_trip"]["name"]
