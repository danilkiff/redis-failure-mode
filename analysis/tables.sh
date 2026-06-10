#!/usr/bin/env bash
# Aggregate every results/*/summary.json into results/analysis/tables.md.
# Needs the duckdb CLI; no other dependencies. Run from anywhere in the repo.
# Runs that failed the harness validity contract are excluded and listed.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p results/analysis

SRC="read_json('results/*/summary.json', union_by_name=true, filename=true)"
q() { duckdb -markdown -c "$1"; }

{
  echo "## Failover / split-brain — Redis family (acknowledged-write loss)"
  echo
  q "SELECT store || if(variant = 'default', '', '/' || variant) AS store,
            count(*) AS runs,
            round(avg(acked_writes))::INT AS \"acked (mean)\",
            round(avg(lost_acked_writes))::INT AS \"lost acked (mean)\",
            min(lost_acked_writes) || '..' || max(lost_acked_writes) AS \"lost min..max\",
            round(100 * avg(loss_rate), 1) || '%' AS \"loss rate\",
            round(avg(acked_in_partition_window))::INT AS \"acked in partition\",
            sum(failover_happened::INT) || '/' || count(*) AS failover
     FROM $SRC
     WHERE acked_writes IS NOT NULL AND coalesce(valid, true)
       AND store IN ('redis', 'valkey', 'keydb')
     GROUP BY ALL ORDER BY \"lost acked (mean)\" DESC"
  echo
  echo "## Failover loss by phase — Redis family (mean per run)"
  echo
  q "SELECT store || if(variant = 'default', '', '/' || variant) AS store,
            round(avg(lost_pre_partition))::INT AS \"lost before partition\",
            round(avg(lost_in_partition))::INT AS \"lost in partition\",
            round(avg(lost_post_heal))::INT AS \"lost after heal\",
            round(avg(last_loss_after_heal_s), 1) AS \"last loss after heal, s\"
     FROM $SRC
     WHERE acked_writes IS NOT NULL AND coalesce(valid, true)
       AND store IN ('redis', 'valkey', 'keydb')
     GROUP BY ALL ORDER BY \"lost after heal\" DESC"
  echo
  echo "## Single-node crash / power loss — Redis (acknowledged-write loss)"
  echo
  q "SELECT store || '/' || config AS \"store/config\",
            count(*) AS runs,
            round(avg(acked_before_crash))::INT AS \"acked pre-crash\",
            round(avg(survivors))::INT AS survivors,
            round(avg(lost_acked_writes))::INT AS \"lost acked (mean)\",
            min(lost_acked_writes) || '..' || max(lost_acked_writes) AS \"lost min..max\",
            round(avg(est_seconds_lost), 2) AS \"≈ seconds lost\",
            round(avg(throughput_ops_s))::INT AS \"ops/s\"
     FROM $SRC
     WHERE config IS NOT NULL AND store = 'redis' AND coalesce(valid, true)
     GROUP BY ALL ORDER BY \"lost acked (mean)\" DESC"
  echo
  echo "## Appendix: consensus stores under the identical nemesis (out of report scope)"
  echo
  q "SELECT store, count(*) AS runs,
            round(avg(acked_writes))::INT AS \"acked (mean)\",
            round(avg(lost_acked_writes))::INT AS \"lost acked (mean)\",
            round(avg(acked_in_partition_window))::INT AS \"acked in partition\",
            sum(failover_happened::INT) || '/' || count(*) AS failover
     FROM $SRC
     WHERE acked_writes IS NOT NULL AND coalesce(valid, true)
       AND store IN ('etcd', 'zookeeper', 'consul')
     GROUP BY ALL ORDER BY \"acked (mean)\" DESC"
  echo
  q "SELECT store || '/' || config AS \"store/config\", count(*) AS runs,
            round(avg(acked_before_crash))::INT AS \"acked pre-crash\",
            round(avg(survivors))::INT AS survivors,
            round(avg(lost_acked_writes))::INT AS \"lost acked (mean)\",
            round(avg(throughput_ops_s))::INT AS \"ops/s\"
     FROM $SRC
     WHERE config IS NOT NULL AND store <> 'redis' AND coalesce(valid, true)
     GROUP BY ALL"

  INVALID=$(duckdb -csv -noheader -c \
    "SELECT count(*) FROM $SRC WHERE NOT coalesce(valid, true)")
  if [ "$INVALID" != "0" ]; then
    echo
    echo "## Excluded: runs that failed the validity contract"
    echo
    q "SELECT regexp_extract(filename, 'results/([^/]+)/', 1) AS run,
              array_to_string(validity_failures, ', ') AS \"failed checks\"
       FROM $SRC WHERE NOT coalesce(valid, true) ORDER BY run"
  fi
} > results/analysis/tables.md

cat results/analysis/tables.md
echo
echo "wrote results/analysis/tables.md"
