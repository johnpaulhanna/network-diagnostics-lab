"""Collect measurements from an isolated, two-host Mininet topology."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, replace
from statistics import median
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mininet.node import Host


SENDER_IP = "10.0.0.1"
RECEIVER_IP = "10.0.0.2"
PING_COUNT = 50
BATCH_IDS = ("smoke", "1", "2", "3", "4", "5", "6", "challenge")
CSV_COLUMNS = (
    "batch_id",
    "run_id",
    "condition",
    "delay_ms",
    "configured_loss_pct",
    "rate_mbps",
    "streams",
    "median_rtt_ms",
    "measured_loss_pct",
    "receiver_mbps",
    "retransmissions",
)
PING_COUNTS = re.compile(r"^(\d+) packets transmitted, (\d+) (?:packets )?received\b", re.M)
PING_LATENCIES = re.compile(r"\btime[=<](\d+(?:\.\d+)?)\s*ms\b")


class ProbeError(RuntimeError):
    """The lab could not obtain a complete measurement."""


@dataclass(frozen=True)
class Scenario:
    condition: str
    delay_ms: int = 0
    configured_loss_pct: int = 0
    rate_mbps: int = 50
    streams: int = 1


def scenarios_for_batch(batch_id: str, reduced: bool = False) -> list[Scenario]:
    smoke = [
        Scenario("healthy"),
        Scenario("delay", delay_ms=25),
        Scenario("loss", configured_loss_pct=4),
        Scenario("bandwidth", rate_mbps=20),
    ]
    if batch_id == "smoke":
        return smoke

    if batch_id == "challenge":
        conditions = [
            Scenario("healthy"),
            Scenario("delay", delay_ms=12),
            Scenario("loss", configured_loss_pct=2),
            Scenario("bandwidth", rate_mbps=35),
        ] * 3
    else:
        conditions = smoke + [
            Scenario("healthy"),
            Scenario("delay", delay_ms=50),
            Scenario("loss", configured_loss_pct=8),
            Scenario("bandwidth", rate_mbps=10),
        ]

    scenarios = smoke if reduced else [
        replace(scenario, streams=streams)
        for scenario in conditions
        for streams in (1, 4)
    ]
    random.Random(f"network-slowdown-lab:{batch_id}").shuffle(scenarios)
    return scenarios


def parse_ping(output: str) -> tuple[float, float]:
    counts = PING_COUNTS.search(output)
    samples = [float(sample) for sample in PING_LATENCIES.findall(output)]
    if counts is None:
        raise ProbeError("ping packet counts are missing")
    sent, received = map(int, counts.groups())
    if sent != PING_COUNT or not 0 < received <= sent or len(samples) != received:
        raise ProbeError("ping did not return a complete set of measurement fields")

    return median(samples), 100 * (sent - received) / sent


def parse_iperf(output: str) -> tuple[float, int]:
    try:
        report = json.loads(output)
        if report.get("error"):
            raise ProbeError(f"iperf3 reported {report['error']}")
        bits_per_second = report["end"]["sum_received"]["bits_per_second"]
        retransmissions = report["end"]["sum_sent"]["retransmits"]
        if not math.isfinite(bits_per_second) or bits_per_second <= 0:
            raise ProbeError("iperf3 reported no usable receiver throughput")
        if type(retransmissions) is not int or retransmissions < 0:
            raise ProbeError("iperf3 retransmissions are invalid")
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ProbeError("iperf3 throughput or retransmissions are missing") from error

    return bits_per_second / 1_000_000, retransmissions


def run_in_host(host: Host, args: list[str], timeout: float) -> str:
    with host.popen(args, text=True, env={**os.environ, "LC_ALL": "C"}) as process:
        try:
            output, errors = process.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            process.kill()
            process.communicate()
            if isinstance(error, KeyboardInterrupt):
                raise
            raise ProbeError(f"{args[0]} exceeded its {timeout:g}-second timeout") from error

        if process.returncode:
            details = errors.strip() or (output.strip().splitlines() or [""])[-1]
            detail_text = f" ({details})" if details else ""
            raise ProbeError(f"{args[0]} exited with status {process.returncode}{detail_text}")
    return output


def wait_for_server(receiver: Host, server: subprocess.Popen) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if server.poll() is not None:
            _, errors = server.communicate()
            raise ProbeError(f"iperf3 server stopped during startup ({errors.strip()})")
        if run_in_host(receiver, ["ss", "-H", "-ltn", "sport = :5201"], timeout=3).strip():
            return
        time.sleep(0.1)
    raise ProbeError("iperf3 did not start listening on the receiver")


def stop_server(server: subprocess.Popen) -> None:
    if server.poll() is None:
        server.terminate()
    try:
        server.communicate(timeout=3)
    except subprocess.TimeoutExpired:
        server.kill()
        server.communicate()


def collect_run(sender: Host, scenario: Scenario) -> dict[str, float | int]:
    run_in_host(
        sender,
        [
            "tc", "qdisc", "replace", "dev", str(sender.defaultIntf()), "root", "netem",
            "delay", f"{scenario.delay_ms}ms", "loss", f"{scenario.configured_loss_pct}%",
            "rate", f"{scenario.rate_mbps}mbit",
        ],
        timeout=5,
    )
    # Measure latency before sending bulk traffic so the probe itself does not load the link.
    ping_args = ["ping", "-n", "-c", str(PING_COUNT), "-i", "0.05", "-W", "1", RECEIVER_IP]
    latency, loss = parse_ping(run_in_host(sender, ping_args, timeout=20))
    iperf_args = [
        "iperf3", "-c", RECEIVER_IP, "-J", "-t", "10", "-P", str(scenario.streams),
        "--connect-timeout", "5000",
    ]
    throughput, retransmissions = parse_iperf(run_in_host(sender, iperf_args, timeout=35))
    return {
        "median_rtt_ms": round(latency, 4),
        "measured_loss_pct": round(loss, 4),
        "receiver_mbps": round(throughput, 6),
        "retransmissions": retransmissions,
    }


def collect_batch(batch_id: str, reduced: bool) -> list[dict[str, str | float | int]]:
    from mininet.net import Mininet

    net = Mininet(controller=None, build=False, ipBase="10.0.0.0/24")
    try:
        sender = net.addHost("sender", ip=f"{SENDER_IP}/24")
        receiver = net.addHost("receiver", ip=f"{RECEIVER_IP}/24")
        net.addLink(sender, receiver)
        net.start()
        # Inspect real packets in the emulator rather than large offloaded segments.
        for host in (sender, receiver):
            run_in_host(
                host,
                ["ethtool", "-K", str(host.defaultIntf()), "tso", "off", "gso", "off", "gro", "off"],
                timeout=5,
            )
        run_in_host(sender, ["ping", "-n", "-q", "-c", "1", "-W", "1", RECEIVER_IP], timeout=4)
        server = receiver.popen(
            ["iperf3", "-s", "-B", RECEIVER_IP],
            stdout=subprocess.DEVNULL,
            text=True,
            env={**os.environ, "LC_ALL": "C"},
        )
        try:
            wait_for_server(receiver, server)
            scenarios = scenarios_for_batch(batch_id, reduced)
            rows = []
            for index, scenario in enumerate(scenarios, start=1):
                run_id = f"{batch_id}-{index:02d}"
                print(
                    f"Batch {batch_id}, run {index}/{len(scenarios)}: {scenario.condition} "
                    f"({scenario.streams} TCP stream{'s' if scenario.streams != 1 else ''})",
                    file=sys.stderr,
                )
                try:
                    measurements = collect_run(sender, scenario)
                except ProbeError as first_error:
                    print(f"Run {run_id}: {first_error}. Retrying once.", file=sys.stderr)
                    try:
                        measurements = collect_run(sender, scenario)
                    except ProbeError as retry_error:
                        raise ProbeError(f"run {run_id} failed after retry: {retry_error}") from retry_error
                rows.append({
                    "batch_id": batch_id,
                    "run_id": run_id,
                    **asdict(scenario),
                    **measurements,
                })
            return rows
        finally:
            stop_server(server)
    finally:
        net.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", choices=BATCH_IDS, required=True)
    parser.add_argument("--reduced", action="store_true", help="Use one run per condition in a numbered batch.")
    args = parser.parse_args()
    if args.reduced and args.batch == "challenge":
        parser.error("the challenge batch uses the full two-stream experiment")
    if sys.platform != "linux" or os.geteuid() != 0:
        parser.error("run this collector with sudo inside the Linux lab VM")
    missing = [name for name in ("ethtool", "ip", "iperf3", "mnexec", "ping", "ss", "tc") if not shutil.which(name)]
    if missing:
        parser.error(f"missing Linux tools: {', '.join(missing)}. See the README setup commands.")

    try:
        rows = collect_batch(args.batch, args.reduced)
    except (ProbeError, OSError, ImportError) as error:
        print(f"Collection failed and no measurements were written: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Collection interrupted and no measurements were written", file=sys.stderr)
        return 130

    writer = csv.DictWriter(sys.stdout, fieldnames=CSV_COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
