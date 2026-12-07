"""Following circuits across a panel renumbering: pairing ids and carrying history."""

from __future__ import annotations

from span_client import circuit_ids as ci
from span_client.circuit_ids import Row

K = "xc-2606-3ff9r"
NEW4 = "xc-2606-3ff9r-ed53a07659f05c4a-1-16-4"
NEW5 = "xc-2606-3ff9r-ed53a07659f05c4a-1-16-5"


def uid(circuit: str, key: str = "meter/exported-energy") -> str:
    return f"{K}_circuit/{circuit}/{key}"


def test_circuit_number():
    assert ci.circuit_number("circuit-4") == 4
    assert ci.circuit_number(NEW4) == 4
    assert ci.circuit_number("lugs") is None


def test_split_and_remap_uid():
    assert ci.split_uid(K, uid("circuit-4", "trip/possible")) == ("circuit-4", "trip/possible")
    assert ci.split_uid(K, f"{K}_lugs/x/y") is None
    assert ci.split_uid(K, f"{K}_circuit/only") is None
    assert ci.remap_uid(K, uid("circuit-4"), {"circuit-4": NEW4}) == uid(NEW4)
    assert ci.remap_uid(K, uid("circuit-9"), {"circuit-4": NEW4}) is None


def test_plan_pairs_by_number_even_with_duplicates_registered():
    # Entities of the new ids exist too: they are the duplicates, not stale ids.
    uids = [uid("circuit-4"), uid("circuit-5"), uid(NEW4), uid(NEW5)]
    assert ci.plan_remap(K, uids, [NEW4, NEW5]) == {"circuit-4": NEW4, "circuit-5": NEW5}


def test_plan_leaves_ids_the_panel_still_lists():
    assert ci.plan_remap(K, [uid("circuit-4")], ["circuit-4"]) == {}


def test_plan_skips_ambiguous_pairs():
    # Two live ids with one number, or two stale ids with one number: no guess.
    assert ci.plan_remap(K, [uid("circuit-4")], [NEW4, "other-4"]) == {}
    assert ci.plan_remap(K, [uid("circuit-4"), uid("old-4")], [NEW4]) == {}
    # No circuit with that number any more.
    assert ci.plan_remap(K, [uid("circuit-4")], [NEW5]) == {}


def test_remap_ids_swaps_and_dedupes():
    assert ci.remap_ids(["circuit-4", "x", NEW4], {"circuit-4": NEW4}) == [NEW4, "x"]


def hour(h: int) -> int:
    return h


def test_energy_sum_continues_the_old_series():
    old = [Row(1, state=100.0, sum=10.0), Row(2, state=101.0, sum=11.0)]
    # The new entity starts its sum at 0 with the register at 101.5.
    new = [Row(5, state=101.5, sum=0.0), Row(6, state=102.5, sum=1.0)]
    out = ci.merge_rows(old, new)
    assert [(r.start, r.state, r.sum) for r in out] == [(5, 101.5, 11.5), (6, 102.5, 12.5)]


def test_register_that_went_back_adds_no_negative_gap():
    old = [Row(1, state=100.0, sum=10.0)]
    new = [Row(5, state=99.0, sum=0.0)]
    assert ci.merge_rows(old, new)[0].sum == 10.0


def test_means_are_copied_as_they_are():
    old = [Row(1, mean=5.0, min=1.0, max=9.0)]
    new = [Row(5, mean=7.0, min=2.0, max=8.0)]
    assert ci.merge_rows(old, new) == new


def test_rows_inside_the_old_series_are_left_out_and_a_repeat_adds_nothing():
    old = [Row(1, state=1.0, sum=1.0)]
    new = [Row(5, state=2.0, sum=0.0)]
    first = ci.merge_rows(old, new)
    assert len(first) == 1
    assert ci.merge_rows(old + first, new) == []


def test_no_old_series_takes_the_new_rows_whole():
    new = [Row(5, state=2.0, sum=0.0)]
    assert ci.merge_rows([], new) == new


def lugs_uid(lugs_id: str, key: str = "meter/imported-energy") -> str:
    return f"{K}_lugs/{lugs_id}/{key}"


NEW_LUGS = "xc-2606-3ff9r-ed53a07659f05c4a-1-21-2"


def test_lugs_pair_by_direction():
    uids = [lugs_uid(f"{K}-lugs-up"), lugs_uid(f"{K}-lugs-dn"), lugs_uid(NEW_LUGS)]
    live = {NEW_LUGS: "UPSTREAM"}
    assert ci.plan_lugs_remap(K, uids, live) == {f"{K}-lugs-up": NEW_LUGS}


def test_lugs_ambiguous_or_missing_direction_is_left_alone():
    uids = [lugs_uid(f"{K}-lugs-up")]
    assert ci.plan_lugs_remap(K, uids, {"a": "UPSTREAM", "b": "UPSTREAM"}) == {}
    assert ci.plan_lugs_remap(K, uids, {"a": "DOWNSTREAM"}) == {}
    assert ci.plan_lugs_remap(K, uids, {f"{K}-lugs-up": "UPSTREAM"}) == {}


def test_remap_lugs_uid():
    old = f"{K}-lugs-up"
    assert ci.remap_uid(K, lugs_uid(old), {old: NEW_LUGS}, "lugs") == lugs_uid(NEW_LUGS)
    assert ci.remap_uid(K, lugs_uid(old), {old: NEW_LUGS}) is None
