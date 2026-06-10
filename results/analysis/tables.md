## Failover / split-brain — Redis family (acknowledged-write loss)

|     store      | runs | acked (mean) | lost acked (mean) | lost min..max | loss rate | acked in partition | failover |
|----------------|-----:|-------------:|------------------:|---------------|-----------|-------------------:|----------|
| valkey         | 3    | 127007       | 44975             | 44909..45094  | 35.4%     | 41104              | 3/3      |
| redis          | 3    | 127167       | 44936             | 44756..45105  | 35.3%     | 41201              | 3/3      |
| keydb          | 3    | 127141       | 44842             | 44777..44955  | 35.3%     | 41179              | 3/3      |
| redis/minrepl1 | 3    | 92690        | 29405             | 28822..30459  | 31.7%     | 41267              | 3/3      |

## Failover loss by phase — Redis family (mean per run)

|     store      | lost before partition | lost in partition | lost after heal | last loss after heal, s |
|----------------|----------------------:|------------------:|----------------:|------------------------:|
| valkey         | 2193                  | 24111             | 18671           | 10.9                    |
| redis          | 2187                  | 24085             | 18665           | 10.9                    |
| keydb          | 2201                  | 24072             | 18570           | 10.8                    |
| redis/minrepl1 | 2173                  | 24228             | 3004            | 1.8                     |

## Single-node crash / power loss — Redis (acknowledged-write loss)

|  store/config  | runs | acked pre-crash | survivors | lost acked (mean) | lost min..max  | ≈ seconds lost | ops/s |
|----------------|-----:|----------------:|----------:|------------------:|----------------|---------------:|------:|
| redis/rdb      | 3    | 213467          | 0         | 213467            | 211110..215114 | 12.0           | 17787 |
| redis/everysec | 3    | 213633          | 205198    | 8435              | 5257..10312    | 0.47           | 17802 |
| redis/always   | 3    | 2781            | 2783      | 0                 | 0..0           | 0.0            | 232   |

## Appendix: consensus stores under the identical nemesis (out of report scope)

|   store   | runs | acked (mean) | lost acked (mean) | acked in partition | failover |
|-----------|-----:|-------------:|------------------:|-------------------:|----------|
| zookeeper | 3    | 12327        | 0                 | 1714               | 3/3      |
| etcd      | 3    | 10144        | 0                 | 2559               | 3/3      |
| consul    | 3    | 2064         | 0                 | 452                | 3/3      |

| store/config | runs | acked pre-crash | survivors | lost acked (mean) | ops/s |
|--------------|-----:|----------------:|----------:|------------------:|------:|
| etcd/wal     | 3    | 4694            | 4699      | 0                 | 391   |
