"""Turn an operation history + final read into acknowledged-write-loss numbers.

The headline metric is ``lost_acked_writes``: members the store positively acknowledged that
are absent from the final state. That is data loss in the strongest sense — the client was
told success and the data is gone.

Given the partition/heal instants, losses are also split by phase (acked before the
partition, inside it, after heal) and acks are counted inside the partition window — the
in-window ack count is what proves a consensus store's majority side kept serving.
"""
from __future__ import annotations

from collections import Counter


def analyze(records, final_set, t_partition=None, t_heal=None):
    final_set = set(final_set)
    acked, failed, by_member = set(), set(), {}
    for r in records:
        if r["status"] == "ok":
            acked.add(r["member"])
            by_member[r["member"]] = r
        else:
            failed.add(r["member"])

    lost = acked - final_set
    lost_by_role, lost_by_target = Counter(), Counter()
    for m in lost:
        r = by_member.get(m, {})
        lost_by_role[r.get("role", "?")] += 1
        lost_by_target[r.get("target", "?")] += 1

    acked_by_role = Counter(r["role"] for r in records if r["status"] == "ok")

    phases = {}
    if t_partition is not None and t_heal is not None:
        acked_pre = acked_in = acked_post = 0
        by_phase = Counter()
        last_lost_t = None
        for r in records:
            if r["status"] != "ok":
                continue
            t = r["t1"]
            if t < t_partition:
                acked_pre += 1
            elif t <= t_heal:
                acked_in += 1
            else:
                acked_post += 1
            if r["member"] not in lost:
                continue
            if t < t_partition:
                by_phase["pre"] += 1
            elif t <= t_heal:
                by_phase["during"] += 1
            else:
                by_phase["post"] += 1
                last_lost_t = t if last_lost_t is None else max(last_lost_t, t)
        phases = {
            "acked_pre_partition": acked_pre,
            "acked_in_partition_window": acked_in,
            "acked_post_heal": acked_post,
            "lost_pre_partition": by_phase["pre"],
            "lost_in_partition": by_phase["during"],
            "lost_post_heal": by_phase["post"],
            "last_loss_after_heal_s": round(last_lost_t - t_heal, 2) if last_lost_t else None,
        }

    return {
        "acked_writes": len(acked),
        "final_set_size": len(final_set),
        "lost_acked_writes": len(lost),
        "loss_rate": round(len(lost) / max(1, len(acked)), 4),
        "failed_ops": len(failed),
        "failed_but_present": len(failed & final_set),
        "acked_by_role": dict(acked_by_role),
        "lost_by_role": dict(lost_by_role),
        "lost_by_target": dict(lost_by_target),
        **phases,
        "lost_sample": sorted(lost)[:15],
    }
