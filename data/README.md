# Lab data

These CSVs contain measurements collected on December 2, 2026, on an Apple Silicon Mac running Ubuntu 24.04.4 ARM64 in Lima. Each row summarizes one experiment between two Mininet hosts on a direct virtual Ethernet link. Linux `tc netem` applied a known condition on the sender's outgoing interface. Each experiment sent 50 pings at 50 ms intervals, then ran a 10-second TCP `iperf3` transfer.

| File | Runs | Purpose |
| --- | ---: | --- |
| `smoke.csv` | 4 | One run per condition for the smoke check and before-and-after latency chart |
| `batch-1.csv` through `batch-4.csv` | 64 | Train the depth-3 decision tree |
| `batch-5.csv` and `batch-6.csv` | 32 | Compare the fixed threshold rule and the tree on held-out batches |
| `challenge.csv` | 24 | Compare the same predictors on milder conditions without retraining |

Each numbered batch contains four runs per condition, evenly split between one and four concurrent TCP streams. The challenge contains six runs per condition with the same stream split. Scenario order is seeded by batch. Packet loss and VM timing can vary between collections. Use the checked-in CSVs to reproduce the reported scores.

## Experiment settings

| Condition | Main study | Challenge |
| --- | --- | --- |
| Healthy | 50 Mbps | 50 Mbps |
| Delay | 25 or 50 ms added one-way delay | 12 ms added one-way delay |
| Loss | 4% or 8% configured loss | 2% configured loss |
| Bandwidth | 10 or 20 Mbps cap | 35 Mbps cap |

The default link uses 50 Mbps, 0 ms of added delay, and 0% configured loss. Each scenario changes one setting. The smoke check uses the default link, 25 ms delay, 4% loss, and a 20 Mbps cap with one TCP stream in each run.

## CSV columns

| Column | Role | Definition |
| --- | --- | --- |
| `batch_id` | Identifier | `1` through `6`, `smoke`, or `challenge` |
| `run_id` | Identifier | Unique batch ID and run index, such as `5-03` |
| `condition` | Target label | Configured condition: `healthy`, `delay`, `loss`, or `bandwidth` |
| `delay_ms` | Setting | One-way delay added on the sender, in milliseconds |
| `configured_loss_pct` | Setting | Packet-drop probability, expressed as a percentage |
| `rate_mbps` | Setting | Configured sending rate in megabits per second |
| `streams` | Setting | Number of parallel TCP streams, either `1` or `4` |
| `median_rtt_ms` | Feature | Median round-trip time of successful pings, in milliseconds |
| `measured_loss_pct` | Feature | Percentage of the 50 pings with no reply |
| `receiver_mbps` | Feature | Aggregate throughput reported by the TCP receiver, in megabits per second |
| `retransmissions` | Feature | Aggregate TCP retransmissions reported by the sender |

The decision tree uses the four measured features. The threshold rule uses the first three. A measured zero for ping loss or retransmissions is a valid observation. An incomplete probe is retried once. If the retry fails, the collector reports the failure and exits before writing the batch.

## Inspect the generated database

The [analysis command](../README.md#reproduce-the-analysis) creates `network_lab.sqlite` with one `runs` table. The generated `phase` column marks `training`, `heldout`, or `challenge`. This query checks the phase split and reports mean receiver throughput by condition.

```sql
SELECT phase, condition, COUNT(*) AS runs,
       ROUND(AVG(receiver_mbps), 2) AS mean_receiver_mbps
FROM runs
GROUP BY phase, condition
ORDER BY phase, condition;
```
