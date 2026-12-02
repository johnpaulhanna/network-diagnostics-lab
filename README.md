# Python Network Slowdown Lab

[![CI](https://github.com/johnpaulhanna/network-slowdown-lab/actions/workflows/ci.yml/badge.svg)](https://github.com/johnpaulhanna/network-slowdown-lab/actions/workflows/ci.yml)

Can endpoint measurements distinguish added latency, packet loss, and a bandwidth cap? This lab collects data from **120 controlled runs** between two virtual Linux hosts. A depth-3 decision tree reached **1.000 macro F1** on the main held-out batches and **0.748** on a separate challenge with milder conditions.

[Watch the demo](docs/demo.mp4) · [Results](#results) · [Reproduce the analysis](#reproduce-the-analysis) · [Dataset and SQL](data/README.md)

## Results

| Evaluation | Runs | Threshold rule macro F1 | Decision tree macro F1 |
| --- | ---: | ---: | ---: |
| Main study, held-out batches 5–6 | 32 | 0.969 | 1.000 |
| Milder-condition challenge | 24 | 0.600 | 0.748 |

In main study run `5-03`, the link was configured for 4% loss. All 50 pings received replies, and four TCP streams delivered 47.56 Mbps, so the rule predicted a healthy link. The tree followed its branch for low round-trip time and more than 217 retransmissions. The run recorded 1,817 retransmissions and the tree correctly predicted packet loss.

In the milder challenge, the six runs with a 35 Mbps cap delivered 33.22–33.45 Mbps. All six exceeded the rule’s 30 Mbps cutoff, and only one fell below the tree’s learned 33.30 Mbps cutoff. The tree identified all six mild packet-loss runs, including two that the rule classified as healthy.

These scores describe one emulated topology with one impairment per run. Mixed faults and production traffic would need their own evaluation. [Raw metrics](results/metrics.json) · [SQL summary](results/condition_summary.csv)

<details>
<summary>See the confusion matrices and smoke-test chart</summary>

![Confusion matrices for the rule and decision tree on held-out batches](results/heldout_confusion.png)

![Confusion matrices for the rule and decision tree on the milder-condition challenge](results/challenge_confusion.png)

The smoke test recorded 0.056 ms median round-trip time on the healthy link and 29.95 ms after adding 25 ms of one-way delay. It measured 19.03 Mbps with a 20 Mbps cap.

![Median ping round-trip time on the healthy link and with added delay](results/smoke_latency.png)

</details>

## Reproduce the analysis

Use Python 3.11 or newer with `venv` on macOS or Linux. Run these commands as your normal user to replay the saved measurements and run the same unit and saved-data regression checks as CI.

```bash
git clone https://github.com/johnpaulhanna/network-slowdown-lab.git
cd network-slowdown-lab
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python analyze.py --output-dir rerun/results data/batch-*.csv data/challenge.csv
.venv/bin/python analyze.py --smoke data/smoke.csv --output-dir rerun/results
.venv/bin/python -m unittest discover -s tests -v
```

The commands generate a SQLite database, a CSV of SQL aggregates, both model evaluations, and three images under `rerun/results/`. [Dataset fields, provenance, and example SQL](data/README.md)

## How the experiment works

```mermaid
flowchart LR
    A["Sender · ping and iperf3 client"] -->|"Direct virtual Ethernet link · sender egress shaped by tc netem"| B["Receiver · ICMP replies and iperf3 server"]
```

Each run sends 50 pings, then measures TCP throughput for 10 seconds. The collector records median round-trip time, measured ping loss, receiver throughput, and TCP retransmissions. The configured link condition supplies the label. [Mininet](https://mininet.org/overview/) · [Linux netem](https://man7.org/linux/man-pages/man8/tc-netem.8.html) · [iperf3](https://software.es.net/iperf/invoking.html)

The main study includes 96 runs across six shuffled, class-balanced batches with one or four parallel TCP streams. The tree trains on batches 1–4 (64 runs). Both approaches are evaluated on batches 5–6 (32 runs). The separate challenge applies the same fitted tree and fixed rule to 24 new runs with milder settings of 12 ms added delay, 2% configured loss, and a 35 Mbps cap. [Full experiment matrix](data/README.md)

The fixed rule checks for loss at 2% measured ping loss or higher, then delay at 15 ms median round-trip time or higher, then a bandwidth cap below 30 Mbps receiver throughput. Otherwise, it predicts healthy. The tree also uses retransmissions as an input.

## Collect fresh measurements

Tested on Ubuntu 24.04.4 ARM64 with Linux 6.8.0-134-generic, Mininet 2.3.0, iperf3 3.16, Matplotlib 3.6.3, and scikit-learn 1.4.1.post1.

On an Apple Silicon Mac with Lima installed, run these commands from the cloned project directory. On Ubuntu 24.04, begin with the package installation. [Lima templates](https://lima-vm.io/docs/templates/) · [Ubuntu Mininet package](https://packages.ubuntu.com/en/noble/mininet)

```bash
limactl start --yes --name=network-lab --vm-type=vz --containerd=none \
  --mount-only "${PWD}:w" template:ubuntu-24.04
limactl shell --workdir "$PWD" network-lab
```

Inside Ubuntu, use `sudo` for the package install and the live collector. The collector needs it to create Mininet network namespaces and apply traffic rules. Run the analysis as your normal user.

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

## Repository map

| Path | Contents |
| --- | --- |
| [`lab.py`](lab.py) | Mininet topology, link settings, and measurement collection |
| [`analyze.py`](analyze.py) | CSV validation, SQLite summaries, model evaluation, and charts |
| [`data/`](data/README.md) | Run-level measurements, dataset documentation, and sample SQL |
| [`results/`](results/) | Published figures, metrics, and condition summaries |
| [`tests/`](tests/) | Unit and saved-data regression tests |
