# Python Network Slowdown Lab

Can ping and throughput measurements tell a healthy link from added delay, packet loss, or a bandwidth bottleneck? This project collects measurements between two virtual Linux hosts and compares a threshold rule with a depth-3 decision tree.

[Watch the demo](docs/demo.mp4)

## What the lab measures

```mermaid
flowchart LR
    A["Sender · ping and iperf3 client"] -->|"Direct virtual Ethernet link · sender egress shaped by tc netem"| B["Receiver · ICMP replies and iperf3 server"]
```

Mininet runs both hosts inside one Ubuntu VM. Each run sends 50 pings, then measures TCP throughput for 10 seconds. The collector records median round-trip time, measured ping loss, receiver throughput, and TCP retransmissions. The configured link condition provides the label. The rule and the tree use only measurements to make predictions. [Mininet overview](https://mininet.org/overview/), [Linux netem](https://man7.org/linux/man-pages/man8/tc-netem.8.html), [iperf3 documentation](https://software.es.net/iperf/invoking.html)

| Condition | Rate | Added one-way delay | Configured packet loss |
| --- | ---: | ---: | ---: |
| Healthy | 50 Mbps | 0 ms | 0% |
| Delay | 50 Mbps | 25 or 50 ms | 0% |
| Loss | 50 Mbps | 0 ms | 4% or 8% |
| Bandwidth | 10 or 20 Mbps | 0 ms | 0% |

The 96 core runs are organized into six shuffled batches of 16. Each batch includes four runs per class, split evenly across one and four parallel TCP streams. The decision tree trains on batches 1–4. Both approaches are scored on batches 5–6. A separate 24-run challenge uses milder conditions of 12 ms delay, 2% configured loss, and a 35 Mbps cap.

The threshold rule predicts loss at 2% measured ping loss or higher, then delay at 15 ms median round-trip time or higher, then a bandwidth bottleneck below 30 Mbps receiver throughput. Otherwise, it predicts healthy.

## Results

The smoke run measured a median round-trip time of 0.056 ms on the healthy link and 29.95 ms after adding 25 ms of one-way delay. The bandwidth-capped run delivered 19.03 Mbps at its 20 Mbps setting.

| Evaluation | Runs | Threshold rule macro F1 | Decision tree macro F1 |
| --- | ---: | ---: | ---: |
| Held-out batches 5–6 | 32 | 0.969 | 1.000 |
| Milder-condition challenge | 24 | 0.600 | 0.748 |

The rule classified one packet-loss run (`5-03`) as healthy. With the link configured for 4% loss, all 50 pings received replies, and four TCP streams delivered 47.56 Mbps. The tree classified the run as packet loss after following a branch for low round-trip time and more than 217 retransmissions. That run recorded 1,817 retransmissions.

In the challenge, the tree recovered both packet-loss cases missed by the rule. The 35 Mbps capped runs delivered 33.22–33.45 Mbps. All six exceeded the rule’s 30 Mbps cutoff, and only run `challenge-18` fell below the tree’s learned 33.30 Mbps cutoff. Both approaches struggled to recognize the milder bandwidth cap.

![Median ping round-trip time on the healthy link and with added delay](results/smoke_latency.png)

![Confusion matrices for the rule and decision tree on held-out batches](results/heldout_confusion.png)

![Confusion matrices for the rule and decision tree on the milder-condition challenge](results/challenge_confusion.png)

The results describe a two-host emulated link with one impairment per run. Mixed faults, other topologies, and production traffic would need their own evaluation.

## Reproduce the lab

Tested on Ubuntu 24.04.4 ARM64 with Linux 6.8.0-134-generic, Mininet 2.3.0, iperf3 3.16, Matplotlib 3.6.3, and scikit-learn 1.4.1.post1.

On an Apple Silicon Mac with Lima installed, run these commands from the project directory. On Ubuntu 24.04, start with the package installation below. [Lima templates](https://lima-vm.io/docs/templates/), [Ubuntu Mininet package](https://packages.ubuntu.com/en/noble/mininet)

```bash
limactl start --yes --name=network-lab --vm-type=vz --containerd=none \
  --mount-only "${PWD}:w" template:ubuntu-24.04
limactl shell --workdir "$PWD" network-lab
```

Install the lab and analysis dependencies inside Ubuntu with `apt-get`.

```bash
sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
  mininet iperf3 iproute2 iputils-ping ethtool python3-matplotlib python3-sklearn
```

### Run one test per condition

```bash
mkdir -p rerun/data
sudo /usr/bin/python3 lab.py --batch smoke > rerun/data/smoke.csv && \
  python3 analyze.py --smoke rerun/data/smoke.csv --output-dir rerun/results
```

The smoke CSV should have four data rows. The healthy and delayed measurements appear in `rerun/results/smoke_latency.png`.

The collector prints progress and probe failures to stderr. It retries a failed run once and exits with an error if that retry fails. A batch writes its CSV after all runs succeed.

### Regenerate the results from the saved data

Run the analysis with Python 3, Matplotlib, and scikit-learn. It loads the CSVs into SQLite, summarizes the measurements by condition with SQL, and evaluates both approaches.

```bash
python3 analyze.py --output-dir rerun/results data/batch-*.csv data/challenge.csv
```

Look for `network_lab.sqlite`, `condition_summary.csv`, `metrics.json`, and the held-out and challenge confusion matrices in `rerun/results/`.

### Collect the full dataset again

Run this block in Ubuntu to collect fresh measurements into `rerun/data/`.

```bash
(
  set -e
  mkdir -p rerun/data
  for batch in 1 2 3 4 5 6; do
    sudo /usr/bin/python3 lab.py --batch "$batch" > "rerun/data/batch-${batch}.csv"
  done
  sudo /usr/bin/python3 lab.py --batch challenge > rerun/data/challenge.csv
  python3 analyze.py --output-dir rerun/results rerun/data/batch-*.csv rerun/data/challenge.csv
)
```
