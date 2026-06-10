"""Turn an operation history + final read into acknowledged-write-loss numbers.

The headline metric is ``lost_acked_writes``: members the store positively acknowledged that
are absent from the final state. That is data loss in the strongest sense — the client was
told success and the data is gone.
"""
from __future__ import annotations

from collections import Counter


def analyze(records, final_set):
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
        "lost_sample": sorted(lost)[:15],
    }
