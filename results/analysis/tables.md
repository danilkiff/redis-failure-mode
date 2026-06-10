## Failover / split-brain (acknowledged-write loss)

| store | runs | acked (mean) | lost acked (mean) | lost min..max | loss rate | failover |
|---|---|---|---|---|---|---|
| redis | 3 | 127,167 | 44,936 | 44756..45105 | 35.3% | yes |
| redis/minrepl1 | 3 | 92,690 | 29,405 | 28822..30459 | 31.7% | yes |
| valkey | 3 | 127,007 | 44,975 | 44909..45094 | 35.4% | yes |
| keydb | 3 | 127,141 | 44,842 | 44777..44955 | 35.3% | yes |
| etcd | 3 | 10,144 | 0 | 0..0 | 0.0% | yes |
| zookeeper | 3 | 5,456 | 0 | 0..0 | 0.0% | yes |
| consul | 3 | 2,295 | 0 | 0..0 | 0.0% | yes |

## Single-node crash / power loss (acknowledged-write loss)

| store/config | runs | acked pre-crash | survivors | lost acked | ≈ seconds lost | throughput ops/s |
|---|---|---|---|---|---|---|
| redis/everysec | 3 | 213,633 | 205,198 | 8,435 | 0.47 | 17,802 |
| redis/always | 3 | 2,781 | 2,783 | 0 | 0.00 | 232 |
| redis/rdb | 3 | 213,467 | 0 | 213,467 | 12.00 | 17,787 |
| etcd/wal | 3 | 4,694 | 4,699 | 0 | 0.00 | 391 |
