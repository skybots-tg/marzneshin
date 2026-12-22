"""Rules the bridge auto-hide obeys, spelled out as tests.

``tools/bridge_state.py`` is what decides whether a location disappears from
every user's subscription, so each rule that protects a working server gets its
own case here. The module is deliberately dependency-free, which is why it can
be imported straight off disk rather than through the ``app`` package.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
import types

import pytest

_TOOLS = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
_STATE_PATH = os.path.join(_TOOLS, "bridge_state.py")
_spec = importlib.util.spec_from_file_location("bridge_state", _STATE_PATH)
bs = importlib.util.module_from_spec(_spec)
# Registered before execution because @dataclass resolves annotations through
# sys.modules; without this the module's own classes cannot be built.
sys.modules["bridge_state"] = bs
_spec.loader.exec_module(bs)

# bridge_lib only reaches marz_common from the functions that talk to the
# database, and the real module refuses to import without the DB password in
# _secrets.py -- which no test has, on purpose.
sys.modules.setdefault("marz_common", types.ModuleType("marz_common"))
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)
import bridge_lib as bl  # noqa: E402

BUSY = bs.EXIT_BUSY_MIN_BYTES * 2
LINK = "25>FR/tcp"


class FakeTarget:
    """The handful of Target attributes roll_up actually reads."""

    def __init__(self, host_id, verdict, *, link=LINK, node_id=25,
                 is_disabled=False, remark=None, exit_node_id=14,
                 witnesses=3, slot="FR", entry_key="universal-2",
                 is_bridge=True, result=None):
        self.host_id = host_id
        self.link_key = link
        self.node_id = node_id
        self.node_name = "AdminVPS RU-2"
        self.node_status = "healthy"
        self.exit_node_id = exit_node_id
        self.slot = slot
        self.variant = "tcp"
        self.entry_key = entry_key
        self.is_bridge = is_bridge
        self.is_disabled = is_disabled
        self.remark = remark or f"host-{host_id}"
        self.result = {"verdict": verdict, "witnesses": witnesses,
                       **(result or {})}


def run(targets, state=None, traffic=None, statuses=None, **kwargs):
    state = state if state is not None else bs.load("/nonexistent/state.json")
    links = bs.roll_up(targets)
    return links, state, bs.decide(
        links, state,
        traffic if traffic is not None else {25: BUSY, 14: BUSY},
        statuses or {25: "healthy", 14: "healthy"},
        remark_of={t.host_id: t.remark for t in targets},
        **kwargs,
    )


def test_one_bad_run_hides_nothing():
    _, state, decisions = run([FakeTarget(1, "fail")])
    assert decisions["disable"] == []
    assert state["links"][LINK]["fail_streak"] == 1


def test_second_consecutive_failure_hides_the_link():
    targets = [FakeTarget(1, "fail"), FakeTarget(2, "fail")]
    _, state, _ = run(targets)
    _, _, decisions = run(targets, state)
    assert decisions["disable"] == [1, 2]


def test_a_recovery_between_failures_resets_the_streak():
    _, state, _ = run([FakeTarget(1, "fail")])
    _, state, _ = run([FakeTarget(1, "pass")], state)
    _, _, decisions = run([FakeTarget(1, "fail")], state)
    assert decisions["disable"] == []


def test_a_live_sibling_keeps_the_link_up():
    """One broken host next to a working one is a config bug, not an outage."""
    targets = [FakeTarget(1, "fail"), FakeTarget(2, "pass")]
    links, _, decisions = run(targets)
    assert links[LINK].verdict == "up"
    assert decisions["disable"] == []


def test_wrong_geo_still_counts_as_traffic_flowing():
    links, _, decisions = run([FakeTarget(1, "wrong_geo")])
    assert links[LINK].verdict == "up"
    assert decisions["disable"] == []


def test_a_reachable_node_moving_nothing_is_hidden_at_once():
    """The panel can see the node, and it has carried nothing: that is real."""
    _, _, decisions = run(
        [FakeTarget(1, "fail")], traffic={25: 0, 14: 0},
        statuses={25: "healthy", 14: "healthy"},
    )
    assert decisions["disable"] == [1]
    assert decisions["links"][LINK]["reason"] == "node_silent"


def test_an_unreachable_node_reports_silence_it_has_not_earned():
    """Usage is collected over the same gRPC link the health flag rides.

    A node the panel cannot route to always reads zero bytes, whether or not
    its users are happily connected, so the shortcut must not fire.
    """
    _, _, decisions = run(
        [FakeTarget(1, "fail")], traffic={25: 0, 14: BUSY},
        statuses={25: "unhealthy", 14: "healthy"},
    )
    assert decisions["disable"] == []
    assert decisions["links"][LINK]["reason"] == "link_down_pending"


def test_one_witness_cannot_take_the_shortcut():
    lone = [FakeTarget(1, "fail", witnesses=1)]
    _, _, decisions = run(lone, traffic={25: 0, 14: 0},
                          statuses={25: "healthy", 14: "healthy"})
    assert decisions["disable"] == []
    assert decisions["links"][LINK]["reason"] == "link_down_pending_alone"


def test_one_witness_still_acts_once_it_has_persisted():
    lone = [FakeTarget(1, "fail", witnesses=1)]
    state = bs.load("/nonexistent/state.json")
    for _ in range(bs.FAIL_STREAK_SINGLE_WITNESS - 1):
        _, state, decisions = run(lone, state)
        assert decisions["disable"] == []
    _, state, decisions = run(lone, state)
    assert decisions["disable"] == [1]


def test_one_failing_link_beside_working_ones_is_not_contested():
    """A busy node proves nothing about one leg among many."""
    targets = [FakeTarget(1, "fail"),
               FakeTarget(2, "pass", link="25>DE/tcp")]
    _, _, decisions = run(targets)
    assert decisions["links"][LINK]["contested"] is False


def test_a_node_failing_everywhere_while_busy_is_not_believed():
    """Fifteen legs do not die in the same second; the probe lost its footing."""
    targets = [FakeTarget(1, "fail"),
               FakeTarget(2, "fail", link="25>DE/tcp"),
               FakeTarget(3, "fail", link="25>NL/tcp")]
    _, state, _ = run(targets)
    _, _, decisions = run(targets, state)
    assert decisions["disable"] == []
    assert decisions["links"][LINK]["contested"] is True
    assert decisions["links"][LINK]["reason"] == "node_unreachable_but_busy"


def _hidden_then_contested():
    """Host 1 is hidden for a real failure, then the whole node starts failing
    the probe while it keeps carrying traffic."""
    before = [FakeTarget(1, "fail"), FakeTarget(2, "pass", link="25>DE/tcp")]
    _, state, _ = run(before)
    _, state, decisions = run(before, state)
    assert decisions["disable"] == [1]
    after = [FakeTarget(1, "fail", is_disabled=True),
             FakeTarget(2, "fail", link="25>DE/tcp"),
             FakeTarget(3, "fail", link="25>NL/tcp")]
    return state, after


def test_a_busy_node_brings_back_what_it_hid_earlier():
    """Yandex.Cloud Elite 1, 08.11.2026: twelve bridges hidden as link_down,
    then three days of node_unreachable_but_busy with the hosts still hidden."""
    state, after = _hidden_then_contested()
    _, state, decisions = run(after, state)
    assert decisions["links"][LINK]["reason"] == "node_unreachable_but_busy"
    assert decisions["enable"] == []
    _, state, decisions = run(after, state)
    assert decisions["enable"] == [1]
    assert decisions["disable"] == []
    assert "1" not in state["auto_disabled"]


def test_one_contested_run_brings_nothing_back():
    state, after = _hidden_then_contested()
    _, state, decisions = run(after, state)
    assert decisions["enable"] == []
    assert state["links"][LINK]["contested_streak"] == 1


def test_a_busy_node_keeps_hosts_hidden_by_hand():
    by_hand = [FakeTarget(9, "fail", is_disabled=True),
               FakeTarget(2, "fail", link="25>DE/tcp"),
               FakeTarget(3, "fail", link="25>NL/tcp")]
    _, state, _ = run(by_hand)
    _, _, decisions = run(by_hand, state)
    assert decisions["enable"] == []


def test_a_node_failing_everywhere_and_silent_is_believed():
    targets = [FakeTarget(1, "fail"), FakeTarget(2, "fail", link="25>DE/tcp")]
    _, _, decisions = run(targets, traffic={25: 0, 14: 0},
                          statuses={25: "unhealthy", 14: "healthy"})
    assert decisions["disable"] == [1, 2]


def test_skipped_links_do_not_age_the_streak():
    _, state, _ = run([FakeTarget(1, "fail")])
    _, state, decisions = run([FakeTarget(1, "skip")], state)
    assert decisions["disable"] == []
    assert state["links"][LINK]["fail_streak"] == 1


def test_only_hosts_this_module_hid_come_back():
    """A host hidden by hand stays hidden however well it probes."""
    hidden_by_hand = [FakeTarget(9, "pass", is_disabled=True)]
    _, state, _ = run(hidden_by_hand)
    _, _, decisions = run(hidden_by_hand, state)
    assert decisions["enable"] == []


def test_a_link_that_recovers_restores_what_it_hid():
    failing = [FakeTarget(1, "fail")]
    _, state, _ = run(failing)
    _, state, decisions = run(failing, state)
    assert decisions["disable"] == [1]

    recovered = [FakeTarget(1, "pass", is_disabled=True)]
    _, state, _ = run(recovered, state)
    _, state, decisions = run(recovered, state)
    assert decisions["enable"] == [1]
    assert "1" not in state["auto_disabled"]


def test_restore_waits_for_the_node_to_carry_traffic_again():
    failing = [FakeTarget(1, "fail")]
    _, state, _ = run(failing)
    _, state, _ = run(failing, state)

    recovered = [FakeTarget(1, "pass", is_disabled=True)]
    quiet = {"traffic": {25: 0, 14: 0},
             "statuses": {25: "unhealthy", 14: "healthy"}}
    _, state, _ = run(recovered, state, **quiet)
    _, state, decisions = run(recovered, state, **quiet)
    assert decisions["enable"] == []
    assert decisions["links"][LINK]["reason"] == "held_no_traffic"
    # A passing link held back from restore is not a contested failure; a brand
    # new node trips this on every link and must not read as an outage.
    assert decisions["links"][LINK]["restore_held"] is True
    assert decisions["links"][LINK]["contested"] is False


def test_silence_we_imposed_ourselves_does_not_block_the_restore():
    """Hidden -> no traffic -> "silent" -> stays hidden is a loop, not a check.

    TR and NL-2 sat in it for ten and six days: both servers alive, answering
    probes from the RU vantages, and unable to come back because the automation
    had taken every visible host off them, so no byte could reach them to prove
    they worked.

    The tally has to be per node. Judged per tier, a FAST host on node 26 looked
    like it belonged to a tier with visible hosts -- in Romania, on a different
    machine -- and stayed stuck.
    """
    failing = [FakeTarget(1, "fail")]
    _, state, _ = run(failing)
    _, state, _ = run(failing, state)

    recovered = [FakeTarget(1, "pass", is_disabled=True)]
    # exit node 14 is healthy and carrying nothing, and not one visible host
    # points at it any more -- the silence is ours, not the node's
    muted = {"traffic": {25: BUSY, 14: 0},
             "statuses": {25: "healthy", 14: "healthy"},
             "visible_counts": {"node": {25: 4}, "exit_node": {}, "total": 4}}
    _, state, _ = run(recovered, state, **muted)
    _, state, decisions = run(recovered, state, **muted)
    assert decisions["enable"] == [1]


def test_an_exit_still_in_use_must_still_earn_its_restore():
    """The exception is only for nodes nobody can reach any more."""
    failing = [FakeTarget(1, "fail")]
    _, state, _ = run(failing)
    _, state, _ = run(failing, state)

    recovered = [FakeTarget(1, "pass", is_disabled=True)]
    quiet = {"traffic": {25: BUSY, 14: 0},
             "statuses": {25: "healthy", 14: "healthy"},
             "visible_counts": {"node": {25: 4}, "exit_node": {14: 3},
                                "total": 7}}
    _, state, _ = run(recovered, state, **quiet)
    _, state, decisions = run(recovered, state, **quiet)
    assert decisions["enable"] == []
    assert decisions["links"][LINK]["reason"] == "held_no_traffic"


def test_a_visible_twin_blocks_the_restore():
    """Two identical names in one subscription is worse than one hidden host."""
    failing = [FakeTarget(1, "fail", remark="FR")]
    _, state, _ = run(failing)
    _, state, _ = run(failing, state)

    recovered = [FakeTarget(1, "pass", is_disabled=True, remark="FR")]
    links = bs.roll_up(recovered)
    bs.decide(links, state, {25: BUSY, 14: BUSY}, {25: "healthy"},
              visible_by_remark={"FR": [77]}, remark_of={1: "FR"})
    decisions = bs.decide(
        links, state, {25: BUSY, 14: BUSY}, {25: "healthy"},
        visible_by_remark={"FR": [77]}, remark_of={1: "FR"})
    assert decisions["enable"] == []


def test_an_unconfirmed_failure_never_finishes_a_streak():
    """A quick run may start the clock; only a thorough one may act on it."""
    targets = [FakeTarget(1, "fail")]
    state = bs.load("/nonexistent/state.json")
    for _ in range(4):
        links = bs.roll_up(targets)
        decisions = bs.decide(links, state, {25: BUSY, 14: BUSY},
                              {25: "healthy", 14: "healthy"},
                              confirmed_links=set())
    assert decisions["disable"] == []
    assert decisions["links"][LINK]["reason"] == "unconfirmed"
    assert state["links"][LINK]["fail_streak"] == 4


def test_a_confirmed_failure_acts_on_the_streak_it_inherited():
    targets = [FakeTarget(1, "fail")]
    state = bs.load("/nonexistent/state.json")
    links = bs.roll_up(targets)
    bs.decide(links, state, {25: BUSY, 14: BUSY}, {25: "healthy"},
              confirmed_links=set())
    decisions = bs.decide(links, state, {25: BUSY, 14: BUSY}, {25: "healthy"},
                          confirmed_links={LINK})
    assert decisions["disable"] == [1]


def test_the_node_wide_rule_is_off_for_a_filtered_scan():
    """Probing three links of a node says nothing about the other twelve."""
    targets = [FakeTarget(1, "fail"), FakeTarget(2, "fail", link="25>DE/tcp")]
    _, state, _ = run(targets)
    links = bs.roll_up(targets)
    decisions = bs.decide(links, state, {25: BUSY, 14: BUSY}, {25: "healthy"},
                          node_wide_rule=False)
    assert decisions["links"][LINK]["contested"] is False
    assert decisions["disable"] == [1, 2]


def test_links_that_leave_the_fleet_are_forgotten():
    _, state, _ = run([FakeTarget(1, "fail")])
    assert LINK in state["links"]
    run([FakeTarget(2, "pass", link="30>DE/tcp", node_id=30)], state)
    assert LINK not in state["links"]


@pytest.mark.parametrize("verdicts,expected", [
    (["fail", "fail"], "down"),
    (["fail", "pass"], "up"),
    (["skip", "skip"], "skip"),
    (["skip", "fail"], "down"),
])
def test_link_verdict_rollup(verdicts, expected):
    targets = [FakeTarget(i, v) for i, v in enumerate(verdicts, start=1)]
    assert bs.roll_up(targets)[LINK].verdict == expected


# --------------------------------------------------------------------------
# the far end of a bridge: one dead exit used to leave eight entries at once
# --------------------------------------------------------------------------


def legs_to_one_exit(verdict, count=3, exit_node_id=14):
    """The same exit slot reached from several different entry nodes."""
    return [
        FakeTarget(i, verdict, link=f"{20 + i}>FR/tcp", node_id=20 + i,
                   entry_key=f"universal-{i}", exit_node_id=exit_node_id)
        for i in range(1, count + 1)
    ]


def busy_everywhere(targets, exit_node_id=14):
    traffic = {t.node_id: BUSY for t in targets}
    traffic[exit_node_id] = BUSY
    statuses = {t.node_id: "healthy" for t in targets}
    statuses[exit_node_id] = "healthy"
    return {"traffic": traffic, "statuses": statuses}


def test_an_exit_carrying_its_usual_load_is_believed_over_the_probe():
    """Every entry's leg to one exit failing is a claim about the exit."""
    targets = legs_to_one_exit("fail")
    world = busy_everywhere(targets)
    _, state, _ = run(targets, traffic_ratio={14: 0.9}, **world)
    _, _, decisions = run(targets, state, traffic_ratio={14: 0.9}, **world)
    assert decisions["disable"] == []
    reasons = {n["reason"] for n in decisions["links"].values()}
    assert reasons == {"exit_unreachable_but_busy"}


def _hidden_by(targets, world):
    """Every host of ``targets`` hidden by the automation as a dead leg."""
    _, state, _ = run(targets, **world)
    _, state, decisions = run(targets, state, **world)
    assert decisions["disable"] == [t.host_id for t in targets]
    for t in targets:
        t.is_disabled = True
    return state


def test_a_nearly_idle_exit_is_not_busy_however_usual_that_is_for_it():
    """22.12.2026: France at its usual 70 MB brought its dead hosts back."""
    targets = legs_to_one_exit("fail")
    world = busy_everywhere(targets)
    world["traffic"][14] = bs.EXIT_BUSY_MIN_BYTES // 8
    state = _hidden_by(targets, world)
    for _ in range(bs.PASS_STREAK_TO_RESTORE + 1):
        _, state, decisions = run(targets, state, traffic_ratio={14: 1.0}, **world)
        assert decisions["enable"] == []
    assert {n["reason"] for n in decisions["links"].values()} == {"link_down"}


def test_a_busy_exit_does_not_vouch_for_an_entry_that_carries_nothing():
    """The exit's bytes came through other entries, not through a dead one."""
    targets = legs_to_one_exit("fail")
    world = busy_everywhere(targets)
    dead = targets[0]
    world["traffic"][dead.node_id] = 0
    world["statuses"][dead.node_id] = "unhealthy"
    state = _hidden_by(targets, world)
    brought_back = set()
    for _ in range(bs.PASS_STREAK_TO_RESTORE):
        _, state, decisions = run(targets, state, traffic_ratio={14: 0.9}, **world)
        brought_back |= set(decisions["enable"])
    assert brought_back == {t.host_id for t in targets[1:]}
    assert decisions["links"][dead.link_key]["reason"] == "link_down"


def test_an_exit_whose_traffic_collapsed_is_taken_at_the_probes_word():
    """20 MB where 5 GB is normal: the probe has corroboration, so act."""
    targets = legs_to_one_exit("fail")
    world = busy_everywhere(targets)
    _, state, _ = run(targets, traffic_ratio={14: 0.004}, **world)
    _, _, decisions = run(targets, state, traffic_ratio={14: 0.004}, **world)
    assert decisions["disable"] == [1, 2, 3]
    assert {n["reason"] for n in decisions["links"].values()} == {"exit_down"}


def test_an_exit_with_no_history_earns_neither_belief():
    """A brand new exit gets the ordinary streak rules, nothing more."""
    targets = legs_to_one_exit("fail")
    world = busy_everywhere(targets)
    _, state, _ = run(targets, **world)
    _, _, decisions = run(targets, state, **world)
    assert decisions["disable"] == [1, 2, 3]
    assert {n["reason"] for n in decisions["links"].values()} == {"link_down"}


def test_one_leg_says_nothing_about_the_exit():
    targets = legs_to_one_exit("fail", count=1)
    world = busy_everywhere(targets)
    _, state, _ = run(targets, traffic_ratio={14: 0.9}, **world)
    _, _, decisions = run(targets, state, traffic_ratio={14: 0.9}, **world)
    assert decisions["disable"] == [1]


def test_a_working_leg_keeps_the_exit_out_of_it():
    """If one entry still gets through, the far end is not the story."""
    targets = legs_to_one_exit("fail") + [
        FakeTarget(9, "pass", link="99>FR/tcp", node_id=99,
                   entry_key="universal-9")]
    world = busy_everywhere(targets)
    _, state, _ = run(targets, traffic_ratio={14: 0.9}, **world)
    _, _, decisions = run(targets, state, traffic_ratio={14: 0.9}, **world)
    assert decisions["disable"] == [1, 2, 3]


def test_the_exit_rule_is_off_for_a_filtered_scan():
    targets = legs_to_one_exit("fail")
    world = busy_everywhere(targets)
    _, state, _ = run(targets, traffic_ratio={14: 0.9},
                      exit_wide_rule=False, **world)
    _, _, decisions = run(targets, state, traffic_ratio={14: 0.9},
                          exit_wide_rule=False, **world)
    assert decisions["disable"] == [1, 2, 3]


# --------------------------------------------------------------------------
# how much of the catalogue one run may take
# --------------------------------------------------------------------------


def many_failing_links(count):
    """Failing legs on different entries, each to its own busy exit slot.

    Distinct slots keep the exit-wide rule out of these cases: they are about
    the rate limits, and a shared exit would hand every one of them the same
    verdict for a different reason.
    """
    return [
        FakeTarget(i, "fail", link=f"{20 + i}>S{i}/tcp", node_id=20 + i,
                   entry_key=f"universal-{i}", slot=f"S{i}",
                   exit_node_id=14)
        for i in range(1, count + 1)
    ]


def counts_for(targets, per_entry=4, per_slot=4):
    return {
        "entry": {t.entry_key: per_entry for t in targets},
        "slot": {t.slot: per_slot for t in targets},
        "total": per_entry * len(targets),
    }


def confirm_twice(targets, **kwargs):
    _, state, _ = run(targets, **kwargs)
    return run(targets, state, **kwargs)


def test_a_run_may_not_empty_the_catalogue_in_one_go():
    targets = many_failing_links(10)
    world = busy_everywhere(targets)
    _, _, decisions = confirm_twice(
        targets, visible_counts=counts_for(targets),
        limits={"per_run": 4}, **world)
    assert len(decisions["disable"]) == 4
    assert len(decisions["deferred"]) == 6
    assert {d["deferred"] for d in decisions["deferred"]} == {"rate_limit_run"}


def test_a_deferred_link_keeps_its_streak_and_comes_back():
    targets = many_failing_links(6)
    world = busy_everywhere(targets)
    kwargs = dict(visible_counts=counts_for(targets), limits={"per_run": 2})
    _, state, _ = run(targets, **kwargs, **world)
    _, state, first = run(targets, state, **kwargs, **world)
    assert len(first["disable"]) == 2
    # Nothing was forgotten: the next run picks up where the budget stopped.
    _, state, second = run(targets, state, **kwargs, **world)
    assert len(second["disable"]) == 2
    assert state["links"]["21>S1/tcp"]["fail_streak"] >= 2


def test_the_last_visible_host_of_an_entry_is_not_taken_quietly():
    targets = many_failing_links(2)
    world = busy_everywhere(targets)
    counts = counts_for(targets, per_entry=1, per_slot=4)
    _, _, decisions = confirm_twice(
        targets, visible_counts=counts, limits={"keep_per_entry": 1}, **world)
    assert decisions["disable"] == []
    assert {d["deferred"] for d in decisions["deferred"]} == {
        "last_visible_entry"}


def test_the_last_visible_host_of_a_country_is_not_taken_quietly():
    targets = many_failing_links(2)
    world = busy_everywhere(targets)
    counts = counts_for(targets, per_entry=4, per_slot=1)
    _, _, decisions = confirm_twice(
        targets, visible_counts=counts, limits={"keep_per_slot": 1}, **world)
    assert decisions["disable"] == []
    assert {d["deferred"] for d in decisions["deferred"]} == {
        "last_visible_slot"}


def test_the_days_allowance_is_spent_across_runs():
    targets = many_failing_links(8)
    world = busy_everywhere(targets)
    counts = dict(counts_for(targets), total=20)
    kwargs = dict(visible_counts=counts,
                  limits={"per_run": 10, "per_day_pct": 15})
    _, state, _ = run(targets, **kwargs, **world)
    _, state, first = run(targets, state, **kwargs, **world)
    assert len(first["disable"]) == 3          # 15% of 20
    _, state, second = run(targets, state, **kwargs, **world)
    assert second["disable"] == []
    assert {d["deferred"] for d in second["deferred"]} == {"rate_limit_day"}


def test_a_hide_the_traffic_counters_confirm_ignores_the_allowance():
    """Corroborated verdicts are not the failure mode the brakes are for."""
    targets = many_failing_links(6)
    traffic = {t.node_id: 0 for t in targets}
    statuses = {t.node_id: "healthy" for t in targets}
    _, _, decisions = confirm_twice(
        targets, traffic=traffic, statuses=statuses,
        visible_counts=counts_for(targets, per_entry=1, per_slot=1),
        limits={"per_run": 1, "keep_per_entry": 1, "keep_per_slot": 1})
    assert len(decisions["disable"]) == 6
    assert decisions["deferred"] == []


def test_a_leg_that_keeps_failing_outlives_the_days_allowance():
    """The allowance may delay a fresh verdict, never a long-proven one.

    It is there so a systemically wrong run costs a few locations instead of
    the catalogue. A leg the probe has watched fail this many times running is
    not that mistake, and holding the hide back only keeps a server users
    cannot reach in every subscription until the date rolls over -- which is
    where 31>FI/tcp sat, visible at twenty-two consecutive failures.
    """
    targets = many_failing_links(8)
    world = busy_everywhere(targets)
    kwargs = dict(visible_counts=dict(counts_for(targets), total=20),
                  limits={"per_run": 10, "per_day_pct": 15})
    state, decisions = None, None
    for _ in range(bs.HIDE_CONFIDENT_STREAK - 1):
        _, state, decisions = run(targets, state, **kwargs, **world)
    # The day's three hides are long spent and the streak is one run short.
    assert decisions["disable"] == []
    assert {d["deferred"] for d in decisions["deferred"]} == {"rate_limit_day"}

    _, state, decisions = run(targets, state, **kwargs, **world)
    assert len(decisions["disable"]) == 8
    assert decisions["deferred"] == []


def test_the_per_run_cap_still_holds_a_long_proven_leg():
    """Only the day's allowance yields to a streak, not the per-run cap.

    How much of the catalogue moves in one go stays worth bounding however sure
    the verdict is: it is the blast radius, not the confidence, that the cap is
    about.
    """
    targets = many_failing_links(4)
    world = busy_everywhere(targets)
    kwargs = dict(visible_counts=counts_for(targets), limits={"per_run": 1})
    state, decisions = None, None
    for _ in range(bs.HIDE_CONFIDENT_STREAK):
        _, state, decisions = run(targets, state, **kwargs, **world)
    assert len(decisions["disable"]) == 1
    assert {d["deferred"] for d in decisions["deferred"]} == {"rate_limit_run"}


# --------------------------------------------------------------------------
# dead servers the last-visible floors used to keep in every subscription
# --------------------------------------------------------------------------

FAST_LINK = "45>i417/tcp"


def lone_fast_host(**result):
    """The only host of a FAST entry, living on its exit node itself.

    ``witnesses`` stays at one: the FAST verdict only listens to the panel.
    """
    return [FakeTarget(1, "fail", link=FAST_LINK, node_id=45,
                       exit_node_id=None, slot="US-3", entry_key="fast-3",
                       is_bridge=False, witnesses=1, result=result)]


def with_floors(targets):
    return dict(visible_counts=counts_for(targets, per_entry=1, per_slot=1),
                limits={"keep_per_entry": 1, "keep_per_slot": 1})


NODE_LOST = dict(traffic={45: 0}, statuses={45: "unhealthy"})


def test_a_node_nobody_reaches_takes_its_direct_host_past_the_floor():
    """US-3, 24.09: the panel lost node 45 and every vantage failed #496."""
    targets = lone_fast_host(witnesses_all=4, reached_anywhere=False)
    _, _, decisions = confirm_twice(targets, **NODE_LOST,
                                    **with_floors(targets))
    assert decisions["disable"] == [1]
    assert decisions["deferred"] == []
    assert decisions["links"][FAST_LINK]["reason"] == "node_down"


def test_a_dead_node_still_needs_two_runs():
    targets = lone_fast_host(witnesses_all=4, reached_anywhere=False)
    _, _, decisions = run(targets, **NODE_LOST, **with_floors(targets))
    assert decisions["disable"] == []


def test_a_direct_host_that_rus_still_reach_waits_for_a_human():
    """RU gets through, so the server is up and only the panel lost it."""
    targets = lone_fast_host(witnesses_all=4, reached_anywhere=True)
    state = None
    for _ in range(bs.FAIL_STREAK_SINGLE_WITNESS):
        _, state, decisions = run(targets, state, **NODE_LOST,
                                  **with_floors(targets))
    assert decisions["disable"] == []
    assert {d["deferred"] for d in decisions["deferred"]} == {
        "last_visible_entry"}


def test_the_panel_alone_cannot_declare_a_node_down():
    """No RU vantage spoke: losing the node and the probe is one fault."""
    targets = lone_fast_host(witnesses_all=1, reached_anywhere=False)
    _, _, decisions = confirm_twice(targets, **NODE_LOST,
                                    **with_floors(targets))
    assert decisions["disable"] == []
    assert decisions["links"][FAST_LINK]["reason"] == "link_down_pending_alone"


def test_a_node_the_panel_still_sees_is_not_node_down():
    targets = lone_fast_host(witnesses_all=4, reached_anywhere=False)
    _, _, decisions = confirm_twice(targets, traffic={45: BUSY},
                                    statuses={45: "healthy"},
                                    **with_floors(targets))
    assert decisions["disable"] == []
    assert decisions["links"][FAST_LINK]["reason"] != "node_down"


def test_a_bridge_behind_an_unreachable_entry_is_left_to_the_floors():
    """The panel's reach into RU entries is patchy by nature.

    Yandex.Cloud-0 is reached through a relay; losing that relay makes the
    node unhealthy while its subscribers carry on. A bridge's fate is also
    shared with its exit, so the entry's lost gRPC is not about this host.
    """
    targets = [FakeTarget(1, "fail",
                          result={"witnesses_all": 4,
                                  "reached_anywhere": False})]
    _, _, decisions = confirm_twice(
        targets, traffic={25: 0, 14: BUSY},
        statuses={25: "unhealthy", 14: "healthy"}, **with_floors(targets))
    assert decisions["disable"] == []
    assert decisions["links"][LINK]["reason"] == "link_down"


# --------------------------------------------------------------------------
# twins on different exits: one remark, two fates
# --------------------------------------------------------------------------


def twin(host_id, exit_node_id, verdict, *, is_disabled, node_id=19,
         remark="ELITE US"):
    t = bl.Target(
        host_id=host_id, remark=remark, is_disabled=is_disabled, weight=0,
        tier="elite", tier_index=None, slot="ELITE US", iso="US",
        inbound_id=host_id, tag="RU->US Bridge", node_id=node_id,
        node_name=f"node-{node_id}", node_status="healthy",
        exit_node_id=exit_node_id, address="1.2.3.4", port=443,
        network="tcp", sni="", pbk="k", sid="", fp="chrome", flow=None,
        path=None)
    t.result = {"verdict": verdict, "witnesses": 3}
    return t


def test_twins_on_different_exits_get_links_of_their_own():
    targets = [twin(133, 17, "pass", is_disabled=True),
               twin(506, 45, "fail", is_disabled=False)]
    bl.mark_split_exits(targets)
    assert [t.link_key for t in targets] == [
        "19>ELITE US@n17/tcp", "19>ELITE US@n45/tcp"]


def test_hosts_on_one_exit_keep_their_link_key():
    """Every link without such a twin keeps its identity and its streaks."""
    targets = [twin(1, 17, "pass", is_disabled=False),
               twin(2, 17, "pass", is_disabled=False),
               twin(3, 45, "pass", is_disabled=False, node_id=32)]
    bl.mark_split_exits(targets)
    assert [t.link_key for t in targets] == [
        "19>ELITE US/tcp", "19>ELITE US/tcp", "32>ELITE US/tcp"]


def test_a_hidden_twin_passing_no_longer_shields_a_dead_one():
    """US-3, 24.09: #506 stayed visible on a dead exit for nine hours.

    Its hidden twin #133 rode a working exit and passed, which kept the shared
    link "up"; and the link's exit was read off #133, so the dead US-3 behind
    #506 never counted as a dead exit. Split, #506 is one more leg into an exit
    whose every leg failed and whose traffic collapsed -- a corroborated hide
    the last-visible floor does not hold.
    """
    targets = [twin(133, 17, "pass", is_disabled=True),
               twin(506, 45, "fail", is_disabled=False)]
    # Another entry's leg into the same dead exit, as the US-3 bridges were.
    targets.append(twin(499, 45, "fail", is_disabled=False, node_id=15))
    targets[-1].slot = "US-3"
    bl.mark_split_exits(targets)
    world = dict(traffic={19: BUSY, 15: BUSY, 17: BUSY, 45: 0},
                 statuses={19: "healthy", 15: "healthy", 17: "healthy",
                           45: "unhealthy"},
                 traffic_ratio={45: 0.0, 17: 1.0})
    _, _, decisions = confirm_twice(targets, **world, **with_floors(targets))
    assert 506 in decisions["disable"]
    assert 133 not in decisions["disable"]
    reasons = decisions["links"]["19>ELITE US@n45/tcp"]["reason"]
    assert reasons == "exit_down"


# --------------------------------------------------------------------------
# the dead man's switch
# --------------------------------------------------------------------------


def test_a_healthy_audit_releases_nothing():
    state = {"auto_disabled": {"1": {"at": int(time.time()) - 600}},
             "scanned_at": int(time.time()) - 60, "links": {}}
    assert bs.hides_to_release(state) == {}


def test_a_silent_audit_hands_back_its_recent_hides():
    now = time.time()
    state = {
        "links": {},
        "scanned_at": int(now) - 5 * 3600,
        "auto_disabled": {
            "1": {"at": int(now) - 3600},        # hidden just before it died
            "2": {"at": int(now) - 40 * 3600},   # long-standing, stands
        },
    }
    assert sorted(bs.hides_to_release(state, now=now)) == [1]


def test_a_long_outage_still_hands_back_what_never_got_reconfirmed():
    """The lease runs from the last verdict, not from now.

    Measured from now, the doubtful set shrank as the outage grew: a hide made
    an hour before the audit wedged counted as "long-standing" twelve hours
    later, and past that point this mechanism handed back nothing at all. The
    audit was once down for three days and every one of its 71 hides aged out
    of reach of the very function meant to question them.
    """
    now = time.time()
    wedged = int(now) - 80 * 3600           # last verdict, three days ago
    state = {
        "links": {},
        "scanned_at": wedged,
        "auto_disabled": {
            "1": {"at": wedged - 3600},         # hidden an hour before it died
            "2": {"at": wedged - 40 * 3600},    # stood for days, stands now
        },
    }
    assert sorted(bs.hides_to_release(state, now=now)) == [1]


def test_a_silent_audit_keeps_the_hides_it_proved_many_times_over():
    """Silence casts doubt on a thin verdict, not on a long-proven one.

    19>TR/tcp was handed back by this mechanism while dead, sat in every
    subscription, and was hidden again by the next full sweep a day later.
    """
    now = time.time()
    state = {
        "links": {
            "25>FR/tcp": {"fail_streak": bs.HIDE_CONFIDENT_STREAK},
            "25>PL/tcp": {"fail_streak": bs.FAIL_STREAK_TO_HIDE},
        },
        "scanned_at": int(now) - 5 * 3600,
        "auto_disabled": {
            "1": {"at": int(now) - 3600, "link": "25>FR/tcp"},
            "2": {"at": int(now) - 3600, "link": "25>PL/tcp"},
        },
    }
    assert sorted(bs.hides_to_release(state, now=now)) == [2]


def test_a_silent_audit_keeps_what_the_byte_counters_condemned():
    """The probe was not the only witness, so its silence proves nothing."""
    now = time.time()
    state = {
        "links": {},
        "scanned_at": int(now) - 5 * 3600,
        "auto_disabled": {
            "1": {"at": int(now) - 3600, "link": "25>FR/tcp",
                  "reason": "exit_down"},
            "2": {"at": int(now) - 3600, "link": "25>PL/tcp",
                  "reason": "link_down"},
        },
    }
    assert sorted(bs.hides_to_release(state, now=now)) == [2]


def test_releasing_keeps_the_trail():
    state = bs.load("/nonexistent/state.json")
    state["auto_disabled"]["7"] = {"link": LINK, "at": 1}
    bs.release(state, [7], by="watchdog_stalled")
    assert "7" not in state["auto_disabled"]
    assert state["released"]["7"]["released_by"] == "watchdog_stalled"


def test_a_state_nobody_ever_scanned_reads_as_ancient():
    assert bs.scan_age({}) > 10 ** 8


def test_releasing_hides_cannot_silence_the_alarm(tmp_path):
    """The release writes the file, so the file's mtime says nothing.

    If staleness were read off the last write, the first release would make the
    audit look alive again and the rest of its hides would stay put for as long
    as it kept failing -- the one situation this whole mechanism exists for.
    """
    path = str(tmp_path / "state.json")
    dead_since = int(time.time()) - 5 * 3600
    bs.save({"links": {}, "auto_disabled": {}, "scanned_at": dead_since}, path)

    state = bs.load(path)
    state["auto_disabled"]["7"] = {"link": LINK, "at": int(time.time()) - 600}
    bs.release(state, [7], by="watchdog_stalled")
    bs.save(state, path)

    assert bs.scan_age(bs.load(path)) >= 5 * 3600


def test_an_upgraded_state_file_keeps_its_only_timestamp(tmp_path):
    path = str(tmp_path / "state.json")
    scanned = int(time.time()) - 7200
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"links": {}, "updated_at": scanned}, f)
    assert bs.load(path)["scanned_at"] == scanned


# --------------------------------------------------------------------------
# hand hides handed over to the automation
# --------------------------------------------------------------------------


def test_an_adopted_hand_hide_comes_back_with_its_link():
    """What `adopt` is for: a leg hidden by hand is no longer hidden for good."""
    hidden_by_hand = [FakeTarget(9, "pass", is_disabled=True)]
    state = bs.load("/nonexistent/state.json")
    assert bs.adopt(state, {9: LINK}) == [9]
    _, state, decisions = run(hidden_by_hand, state)
    assert decisions["enable"] == []            # one clean run is not enough
    _, state, decisions = run(hidden_by_hand, state)
    assert decisions["enable"] == [9]
    assert "9" not in state["auto_disabled"]


def test_an_adopted_host_behind_a_failing_link_stays_hidden():
    state = bs.load("/nonexistent/state.json")
    bs.adopt(state, {9: LINK})
    for _ in range(3):
        _, state, decisions = run([FakeTarget(9, "fail", is_disabled=True)],
                                  state)
        assert decisions["enable"] == []
    assert "9" in state["auto_disabled"]


def test_adopting_leaves_the_automations_own_hides_alone():
    state = {"auto_disabled": {"9": {"link": LINK, "reason": "exit_down",
                                     "at": 123}}}
    assert bs.adopt(state, {9: LINK, 10: "25>PL/tcp"}) == [10]
    assert state["auto_disabled"]["9"] == {"link": LINK,
                                           "reason": "exit_down", "at": 123}
    assert state["auto_disabled"]["10"]["reason"] == bs.ADOPTED_REASON


def test_a_held_host_stays_hidden_however_well_its_link_probes():
    """`hold`: the probe passes a leg that fails under load; the operator wins."""
    state = bs.load("/nonexistent/state.json")
    bs.adopt(state, {9: LINK})
    assert bs.hold(state, [9, 10], "AdminVPS five-then-silence") == [9]
    assert "9" not in state["auto_disabled"]
    assert state["released"]["9"]["released_by"] == "hold: AdminVPS five-then-silence"
    for _ in range(3):
        _, state, decisions = run([FakeTarget(9, "pass", is_disabled=True)], state)
        assert decisions["enable"] == []


def test_a_silent_audit_does_not_hand_back_what_an_operator_hid():
    """The operator saw the leg fail; the audit going quiet does not undo that."""
    now = time.time()
    state = {
        "links": {},
        "scanned_at": int(now) - 5 * 3600,
        "auto_disabled": {
            "1": {"at": int(now) - 3600, "link": "25>FR/tcp",
                  "reason": bs.ADOPTED_REASON},
            "2": {"at": int(now) - 3600, "link": "25>PL/tcp",
                  "reason": "link_down"},
        },
    }
    assert sorted(bs.hides_to_release(state, now=now)) == [2]


def test_an_adopted_host_with_a_visible_twin_stays_hidden():
    twin = [FakeTarget(9, "pass", is_disabled=True, remark="U2 NL"),
            FakeTarget(10, "pass", link="41>NL/tcp", node_id=41, remark="U2 NL")]
    state = bs.load("/nonexistent/state.json")
    bs.adopt(state, {9: LINK})
    for _ in range(2):
        _, state, decisions = run(twin, state,
                                  visible_by_remark={"U2 NL": [10]})
    assert decisions["enable"] == []
