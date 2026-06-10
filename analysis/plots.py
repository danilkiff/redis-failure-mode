"""Aggregate every results/*/summary.json into tables + plots.

Outputs into results/analysis/:
  aggregate.csv         one row per (scenario family, store/config), averaged over repeats
  tables.md             markdown tables (also printed to stdout) for findings.md
  failover_loss.png     acknowledged-writes lost per store under the partition/failover nemesis
  crash_loss.png        acknowledged-writes lost per Redis persistence config (+ etcd) on power loss
  timeline.png          one Redis failover run: cumulative acked vs lost, partition window shaded

Run:  source .venv/bin/activate && python analysis/plots.py
"""
from __future__ import annotations

import glob
import gzip
import json
import os
from collections import defaultdict

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

RESULTS = "results"
OUT = os.path.join(RESULTS, "analysis")


def load_summaries():
    fo, crash = [], []
    for path in glob.glob(os.path.join(RESULTS, "*", "summary.json")):
        try:
            s = json.load(open(path))
        except Exception:
            continue
        s["_dir"] = os.path.dirname(path)
        if "config" in s and "crash" in s.get("scenario", ""):
            crash.append(s)
        elif "acked_writes" in s:
            fo.append(s)
    return fo, crash


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else 0.0


def agg_failover(fo):
    by = defaultdict(list)
    for s in fo:
        key = s.get("variant", "default")
        label = s["store"] if key in ("default", "") else f"{s['store']}/{key}"
        by[label].append(s)
    order = ["redis", "redis/minrepl1", "valkey", "keydb", "etcd", "zookeeper", "consul"]
    rows = []
    for label in sorted(by, key=lambda x: order.index(x) if x in order else 99):
        runs = by[label]
        rows.append(dict(
            label=label, n=len(runs),
            lost=mean([r["lost_acked_writes"] for r in runs]),
            lost_min=min(r["lost_acked_writes"] for r in runs),
            lost_max=max(r["lost_acked_writes"] for r in runs),
            acked=mean([r["acked_writes"] for r in runs]),
            loss_rate=mean([r["loss_rate"] for r in runs]),
            failed=mean([r.get("failed_ops", 0) for r in runs]),
            # single-snapshot heuristic; "observed in >=1 run" avoids under-reporting an
            # election the snapshot happened to miss (see findings.md note on Consul).
            failover=any(r.get("failover_happened") for r in runs),
        ))
    return rows


def agg_crash(crash):
    by = defaultdict(list)
    for s in crash:
        by[f"{s['store']}/{s['config']}"].append(s)
    order = ["redis/everysec", "redis/always", "redis/rdb", "redis/rdb-10s", "etcd/wal"]
    rows = []
    for label in sorted(by, key=lambda x: order.index(x) if x in order else 99):
        runs = by[label]
        rows.append(dict(
            label=label, n=len(runs),
            lost=mean([r["lost_acked_writes"] for r in runs]),
            acked=mean([r["acked_before_crash"] for r in runs]),
            survivors=mean([r["survivors"] for r in runs]),
            loss_rate=mean([r["loss_rate"] for r in runs]),
            thr=mean([r["throughput_ops_s"] for r in runs]),
            secs=mean([r["est_seconds_lost"] for r in runs]),
        ))
    return rows


def md_table(headers, rows):
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join(["---"] * len(headers)) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c) for c in r) + " |")
    return "\n".join(out)


def fmt(x, n=0):
    return f"{x:,.{n}f}"


def plot_failover(rows):
    labels = [r["label"] for r in rows]
    lost = [r["lost"] for r in rows]
    colors = ["#c0392b" if l.startswith(("redis", "valkey", "keydb")) else "#27ae60" for l in labels]
    fig, ax = plt.subplots(figsize=(9, 4.5))
    bars = ax.bar(labels, lost, color=colors)
    ax.set_ylabel("acknowledged writes lost (mean)")
    ax.set_title("Failover / split-brain: acknowledged writes lost under identical nemesis")
    for b, l in zip(bars, lost):
        ax.text(b.get_x() + b.get_width() / 2, b.get_height(), fmt(l),
                ha="center", va="bottom", fontsize=9)
    plt.xticks(rotation=20, ha="right")
    plt.tight_layout()
    fig.savefig(os.path.join(OUT, "failover_loss.png"), dpi=130)
    plt.close(fig)


def plot_crash(rows):
    labels = [r["label"] for r in rows]
    lost = [r["lost"] for r in rows]
    colors = ["#c0392b" if l.startswith("redis") else "#27ae60" for l in labels]
    fig, ax = plt.subplots(figsize=(8, 4.5))
    bars = ax.bar(labels, lost, color=colors)
    ax.set_ylabel("acknowledged writes lost on power loss (mean)")
    ax.set_title("Single-node crash: acked writes lost (replay to last durable point)")
    for b, l, r in zip(bars, lost, rows):
        ax.text(b.get_x() + b.get_width() / 2, b.get_height(),
                f"{fmt(l)}\n(~{r['secs']:.2f}s)", ha="center", va="bottom", fontsize=8)
    plt.xticks(rotation=15, ha="right")
    plt.tight_layout()
    fig.savefig(os.path.join(OUT, "crash_loss.png"), dpi=130)
    plt.close(fig)


def plot_timeline(fo):
    cand = [s for s in fo if s["store"] == "redis" and s.get("variant", "default") == "default"]
    if not cand:
        return
    d = cand[-1]["_dir"]
    fin_p, ev_p = os.path.join(d, "final_state.json"), os.path.join(d, "events.jsonl")
    hist_p, hist_gz = os.path.join(d, "history.jsonl"), os.path.join(d, "history.jsonl.gz")
    if not (os.path.exists(fin_p) and os.path.exists(ev_p)
            and (os.path.exists(hist_p) or os.path.exists(hist_gz))):
        return
    survivors = set(json.load(open(fin_p)))
    with (gzip.open(hist_gz, "rt") if os.path.exists(hist_gz) else open(hist_p)) as fh:
        recs = [json.loads(l) for l in fh]
    t0 = min(r["t0"] for r in recs)
    part = heal = None
    for l in open(ev_p):
        e = json.loads(l)
        if e["kind"] == "partition":
            part = e["t"] - t0
        elif e["kind"] == "heal":
            heal = e["t"] - t0
    dur = max(r["t1"] for r in recs) - t0
    nb = max(10, int(dur / 0.25))
    acked = [0] * (nb + 1)
    lost = [0] * (nb + 1)
    for r in recs:
        if r["status"] != "ok":
            continue
        b = min(nb, int((r["t1"] - t0) / 0.25))
        acked[b] += 1
        if r["member"] not in survivors:
            lost[b] += 1
    xs = [i * 0.25 for i in range(nb + 1)]
    fig, ax = plt.subplots(figsize=(9, 4.5))
    ax.bar(xs, acked, width=0.24, color="#2980b9", label="acked / 0.25s")
    ax.bar(xs, lost, width=0.24, color="#c0392b", label="later lost / 0.25s")
    if part is not None:
        ax.axvspan(part, heal if heal else dur, color="#f39c12", alpha=0.18, label="partition")
    ax.set_xlabel("time (s)")
    ax.set_ylabel("operations per 0.25s bucket")
    ax.set_title("Redis failover: acknowledged writes, and which were later lost")
    ax.legend()
    plt.tight_layout()
    fig.savefig(os.path.join(OUT, "timeline.png"), dpi=130)
    plt.close(fig)


def main():
    os.makedirs(OUT, exist_ok=True)
    fo, crash = load_summaries()
    forows, crows = agg_failover(fo), agg_crash(crash)

    fo_md = md_table(
        ["store", "runs", "acked (mean)", "lost acked (mean)", "lost min..max", "loss rate", "failover"],
        [[r["label"], r["n"], fmt(r["acked"]), fmt(r["lost"]),
          f"{r['lost_min']}..{r['lost_max']}", f"{r['loss_rate']*100:.1f}%",
          "yes" if r["failover"] else "no"] for r in forows])
    cr_md = md_table(
        ["store/config", "runs", "acked pre-crash", "survivors", "lost acked", "≈ seconds lost", "throughput ops/s"],
        [[r["label"], r["n"], fmt(r["acked"]), fmt(r["survivors"]), fmt(r["lost"]),
          f"{r['secs']:.2f}", fmt(r["thr"])] for r in crows])

    text = ("## Failover / split-brain (acknowledged-write loss)\n\n" + fo_md +
            "\n\n## Single-node crash / power loss (acknowledged-write loss)\n\n" + cr_md + "\n")
    with open(os.path.join(OUT, "tables.md"), "w") as f:
        f.write(text)
    json.dump({"failover": forows, "crash": crows}, open(os.path.join(OUT, "aggregate.json"), "w"), indent=2)
    with open(os.path.join(OUT, "aggregate.csv"), "w") as f:
        f.write("family,label,runs,acked,lost,loss_rate,extra\n")
        for r in forows:
            f.write(f"failover,{r['label']},{r['n']},{r['acked']:.0f},{r['lost']:.0f},{r['loss_rate']:.4f},\n")
        for r in crows:
            f.write(f"crash,{r['label']},{r['n']},{r['acked']:.0f},{r['lost']:.0f},{r['loss_rate']:.4f},{r['secs']:.2f}s\n")

    if forows:
        plot_failover(forows)
    if crows:
        plot_crash(crows)
    plot_timeline(fo)
    print(text)
    print(f"\nwrote {OUT}/ (tables.md, aggregate.csv/json, *.png)")


if __name__ == "__main__":
    main()
