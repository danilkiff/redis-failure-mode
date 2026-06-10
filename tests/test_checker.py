"""checker.analyze against synthetic histories with known answers.

Covers both error directions: fabricating losses (a member counted lost that was never
acked, a failed-but-present op counted as loss) and hiding them (an acked member missing
from the final state must always count).
"""
import pytest

from harness import checker


def rec(member, status="ok", t1=1.0, role="routed", target="routed", wid=0):
    r = {"wid": wid, "role": role, "target": target, "member": member,
         "t0": t1 - 0.001, "t1": t1, "status": status}
    if status != "ok":
        r["err"] = "FakeError"
    return r


def test_counts_lost_failed_and_failed_but_present():
    records = [
        rec("a", t1=1.0), rec("b", t1=2.0), rec("c", t1=3.0),
        rec("x", status="fail"), rec("y", status="fail"),
    ]
    s = checker.analyze(records, final_set={"a", "x"})
    assert s["acked_writes"] == 3
    assert s["lost_acked_writes"] == 2
    assert sorted(s["lost_sample"]) == ["b", "c"]
    assert s["failed_ops"] == 2
    assert s["failed_but_present"] == 1     # timed out at the client, committed anyway
    assert s["loss_rate"] == round(2 / 3, 4)


def test_member_never_acked_is_not_loss():
    s = checker.analyze([rec("a")], final_set={"a", "ghost"})
    assert s["lost_acked_writes"] == 0


def test_zero_acked_does_not_divide_by_zero():
    s = checker.analyze([rec("x", status="fail")], final_set=set())
    assert s["acked_writes"] == 0
    assert s["loss_rate"] == 0.0


def test_attribution_by_role_and_target():
    records = [rec("p1", role="pinned", target="redis-master"),
               rec("r1", role="routed", target="routed")]
    s = checker.analyze(records, final_set=set())
    assert s["lost_by_role"] == {"pinned": 1, "routed": 1}
    assert s["lost_by_target"] == {"redis-master": 1, "routed": 1}


# --- phase split (partition at t=10, heal at t=20) -------------------------------

def test_phase_split_and_window_acks():
    records = [
        rec("pre-live", t1=5.0), rec("pre-dead", t1=9.9),
        rec("win-live", t1=15.0), rec("win-dead", t1=12.0),
        rec("post-live", t1=25.0), rec("post-dead1", t1=21.0), rec("post-dead2", t1=28.5),
        rec("failed-win", status="fail", t1=15.0),
    ]
    final = {"pre-live", "win-live", "post-live"}
    s = checker.analyze(records, final, t_partition=10.0, t_heal=20.0)
    assert s["lost_acked_writes"] == 4
    assert s["lost_pre_partition"] == 1
    assert s["lost_in_partition"] == 1
    assert s["lost_post_heal"] == 2
    assert (s["lost_pre_partition"] + s["lost_in_partition"] + s["lost_post_heal"]
            == s["lost_acked_writes"])
    assert s["acked_pre_partition"] == 2
    assert s["acked_in_partition_window"] == 2  # failed op not counted as an ack
    assert s["acked_post_heal"] == 3
    assert s["last_loss_after_heal_s"] == pytest.approx(8.5)


def test_boundary_acks_belong_to_the_window():
    records = [rec("at-partition", t1=10.0), rec("at-heal", t1=20.0)]
    s = checker.analyze(records, set(), t_partition=10.0, t_heal=20.0)
    assert s["acked_in_partition_window"] == 2
    assert s["lost_in_partition"] == 2


def test_no_post_heal_loss_gives_null_last_loss():
    s = checker.analyze([rec("w", t1=15.0)], set(), t_partition=10.0, t_heal=20.0)
    assert s["lost_post_heal"] == 0
    assert s["last_loss_after_heal_s"] is None


def test_no_phase_fields_without_instants():
    s = checker.analyze([rec("a")], {"a"})
    for key in ("acked_in_partition_window", "lost_in_partition", "acked_pre_partition"):
        assert key not in s
