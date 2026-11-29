# Breaker trip monitor

Status: approved.

## Problem

A tripped breaker goes unnoticed until something it feeds is missed. The r202639
schema has no trip or fault property, and the SPAN relay is separate from the
breaker: a tripped breaker leaves `switch/relay` at `CLOSED`.

The one observable sign is that a circuit with a steady idle load drops to zero
and stays there. A confirmed trip looked like this: about 27 W steady, then 0 W
and 0 A within two seconds, relay unchanged, other readings still updating. It
happened at idle, so no high-load precondition may be required.

The monitor infers a trip. Wording is always "lost its load, possible trip".

## Scope

- Local entries only (with or without cloud fallback). Cloud-only entries are
  unchanged: cloud updates can be a minute apart.
- Off by default. Upgrading creates no entities and sends nothing.
- Monitors only. It never operates a relay.

Candidate circuits: `CircuitFacts` with a load role (not solar, battery or other
producers) and not a remote CT. Panel, lugs, site and subdevice power readings
are never candidates.

## Which circuits are monitored

Each candidate's power sensor has hourly long-term statistics. Over the last 90
days:

- **idle level** = median of the hourly minimums
- **zero share** = fraction of hours whose minimum is below 1 W

A circuit qualifies when it has at least 168 hours of statistics, its idle level
is at least 3 W, and its zero share is at most 2 %.

- The 3 W floor excludes circuits that flicker around 1 W when idle.
- The 2 % allowance tolerates outages, restarts and past trips.
- Qualification is computed after Home Assistant has started and then daily. It
  is not recomputed for a circuit with an open alert.
- No recorder, or a power sensor that is not recorded: the circuit does not
  qualify on its own.

The user can override either way per circuit (see Options). A saved "never"
wins over everything.

### Suggestions

A circuit under the 3 W floor is **suggested** when it has enough history, an
idle level of at least 1 W and a zero share of at most 2 %. Suggested circuits
are not monitored until the user enables them.

Statistics are used as recorded, without taking absolute values: a circuit that
swings below zero has negative hourly minimums that hide its passes through
zero, and must be neither monitored nor suggested.

## Detection

Zero means `abs(power) < 1 W`, read from the snapshot, not from the entity.
Unknown power is not zero.

A monitored circuit is **armed** once it has read at least 1 W while the
conditions below hold:

1. the transport is showing local data
2. the circuit's device is ready and its power is known
3. the relay is `CLOSED`, or the circuit has no relay

If any condition fails, the circuit is disarmed and its timer cancelled. This
covers startup, cloud fallback, reconnects and commanded or load-shed opens.

An armed circuit reading zero starts a timer (the **hold**, default 10 s,
5 to 300). Any reading of 1 W or more cancels it. When it expires, the alert
opens only if all conditions still hold and a message has arrived from the panel
within the last 3 s, so a stalled broker cannot turn one zero into an alert.

The alert **clears** after the circuit reads at least 1 W for 10 s without a
break. It does not repeat while open.

Open alerts (circuit id, start time) are saved in a `Store` and restored after a
restart or reload. Turning the monitor off, or setting a circuit to never
monitor, drops its alert without a notification.

## Notifications

One message when alerts open and one when they clear. Alerts opening within 5 s
of each other are sent as one message listing the circuits; none are suppressed.
Clears are grouped the same way.

| Event | Title | Message |
|---|---|---|
| Opened, one | Possible breaker trip | {circuit} lost its load at {time}. Check the breaker. |
| Opened, several | Possible breaker trips | {count} circuits lost their load at {time}: {circuits}. |
| Cleared | Circuit restored | {circuits}: power is back. |

`{circuit}` is the panel's circuit name, not an entity's friendly name, which may
carry the entry title and so the account's email.

Targets are the ones picked in options. Both kinds of Home Assistant notifier
are supported:

- notify actions (`notify.<name>`, e.g. the companion app), called directly
- notify entities, through `notify.send_message`

### Critical circuits

The user can mark circuits as critical. A trip message that includes one is sent
so that it breaks through silent mode:

- Only notify actions named `mobile_app_*` (the companion app) get the extra
  `data`: iOS `push.sound` with `critical: 1` and full volume; Android `ttl: 0`,
  `priority: high`, `channel: alarm_stream`. Each platform ignores the other's.
- Other actions and all notify entities get the normal message: they may reject
  unknown data, and `notify.send_message` takes none. This includes a notify
  group that contains a phone.
- A grouped message is critical if any circuit in it is. "Restored" never is.
- Critical is only ever the user's choice, and includes being monitored. The
  "Monitored circuits" sensor still lists `critical_not_monitored` circuits, which
  settings saved by 1.1.0 or 1.2.0b1 can have until the step is saved again.
- iOS asks the user to allow critical alerts for the app; Android's Do Not
  Disturb behaviour depends on the phone's channel settings.

A send that fails is logged and does not stop the other targets or the monitor.
With no targets picked, the sensors still work.

## Entities

- `binary_sensor`, device class `problem`, on the panel device (where circuit
  entities sit): "{circuit} possible trip". Attributes: `since`, `idle_watts`, `critical`. Unavailable when the
  circuit stops being monitored or local data is not shown; an open alert stays
  `on` through a cloud spell.
- Diagnostic sensor on the panel: "Monitored circuits", the count. Attributes
  list the monitored circuit names and the others with a reason: `suggested`,
  `learning`,
  `idle_too_low`, `often_zero`, `no_history`, `excluded`, plus `critical` and
  `critical_not_monitored`. This is how a user sees what is not covered.

## Options

New entry "Breaker trip monitor" in the local panel's options menu, in two steps.

**Step 1, the monitor**

| Field | Selector | Default |
|---|---|---|
| Monitor for breaker trips | boolean | off |
| Send alerts to | multi-select of notify actions and notify entities | none |
| Seconds at zero before alerting | number, 5 to 300 | 10 |

With the monitor off, saving ends here and the circuit settings are kept.

**Step 2, the circuits**

One set of radio buttons per candidate circuit, in breaker order: **Disabled**,
**Enabled**, **Critical (enabled)**. Critical implies enabled.

- Preselected: the saved setting; otherwise Enabled if the history qualifies the
  circuit, else Disabled. Critical is never preselected on its own.
- A circuit the history doesn't qualify says why next to its name (suggested with
  its idle level, still learning, idle load too low, often off, no history).
- The history is read when the step opens, even if the monitor was off. If it
  can't be read, the form says so, preselects only saved settings and still opens.

Saving, using the same option keys as before:

- Enabled and Critical are stored in `trip_always` (Critical also in
  `trip_critical`), so what the screen showed is monitored as soon as the entry
  reloads, without waiting for the history.
- Disabled is stored in `trip_never` only if it turns off a circuit that was
  preselected or qualifies, or was already there. Otherwise nothing is stored and
  the circuit is monitored once its history qualifies.
- Settings for circuits not listed (currently missing) are kept.
- A saved target that is currently missing stays listed and selected.
- Saving reloads the entry.
- The step aborts, like Controls, if the panel has not been read yet.
- The form text states that a trip is inferred and that this is not a safety
  device.

## Limitations

- A load that switches itself fully off after drawing power looks like a trip.
  Set it to Disabled.
- A trip while Home Assistant, the panel connection or the network is down is not
  detected afterwards, because the circuit is never armed.
- Alerts need Home Assistant and its notification path to have power and
  connectivity.

## Implementation

- `span_client/local/trips.py` (new): pure qualification and state machine,
  taking time and readings as inputs.
- `trip_monitor.py` (new): subscribes to the transport, ticks once a second,
  owns the store and sends notifications.
- `trip_entities.py` (new): the two entity classes.
- `recorder_api.py`: add a read of hourly minimums.
- `config_flow.py`, `strings.json`, translations: the options step and message
  text. Option keys are in `trips.py`.
- `binary_sensor.py`, `sensor.py`: add the entities.
- `__init__.py`: start and stop with the transport.
- `README.md`: a short section including the limitations.

## Tests

Synthetic values only.

- Qualification: each threshold boundary and each reason; overrides.
- Trip replay: steady 27 W, then 0, relay `CLOSED`: alert after the hold.
- No alert: dip shorter than the hold; relay opens (power update arriving before
  the relay update); unknown power; cloud fallback; zero at startup; stalled
  broker.
- Clear: needs 10 s of power; a one-sample blip does not clear.
- Grouping; no repeats; restore after reload.
- Critical: app actions only; a mixed group is critical; restores are not.
- Both notifier kinds; a failing target; no targets.
- Options: preselection, saving changed and untouched circuits, missing target
  kept, abort when unread.
- Suggestions: the 1 W bound, a negative reading, the label on the form.
- Disabled: no entities, no timers; statistics are read only when the circuit
  step opens.

## Not in this version

- Repeat reminders and acknowledgement.
- Trip detection for cloud-only entries.
