import csv
import io
import json
import unittest
from collections import Counter
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from types import ModuleType
from unittest.mock import Mock, call, patch

import lab


CONDITIONS = ("healthy", "delay", "loss", "bandwidth")


def ping_report(latencies):
    replies = [
        f"64 bytes from 10.0.0.2: icmp_seq={index} ttl=64 time={latency} ms"
        for index, latency in enumerate(latencies, start=1)
    ]
    lost = 50 - len(latencies)
    replies.append(f"50 packets transmitted, {len(latencies)} received, {lost * 2}% packet loss")
    return "\n".join(replies)


def iperf_report(bits_per_second=48_250_000, retransmissions=0):
    return json.dumps({
        "end": {
            "sum_received": {"bits_per_second": bits_per_second},
            "sum_sent": {"bits_per_second": 49_000_000, "retransmits": retransmissions},
        },
    })


class BatchTests(unittest.TestCase):
    def test_numbered_batches_repeat_the_balanced_matrix_in_distinct_orders(self):
        expected = Counter({
            (condition, streams): 2 for condition in CONDITIONS for streams in (1, 4)
        })
        settings = {
            "healthy": {(0, 0, 50)},
            "delay": {(25, 0, 50), (50, 0, 50)},
            "loss": {(0, 4, 50), (0, 8, 50)},
            "bandwidth": {(0, 0, 10), (0, 0, 20)},
        }
        orders = set()
        for batch in "123456":
            with self.subTest(batch=batch):
                scenarios = lab.scenarios_for_batch(batch)
                self.assertEqual(scenarios, lab.scenarios_for_batch(batch))
                self.assertEqual(Counter((run.condition, run.streams) for run in scenarios), expected)
                for (condition, streams) in expected:
                    self.assertEqual({
                        (run.delay_ms, run.configured_loss_pct, run.rate_mbps)
                        for run in scenarios
                        if run.condition == condition and run.streams == streams
                    }, settings[condition])
                orders.add(tuple(scenarios))
        self.assertEqual(len(orders), 6)

    def test_smoke_and_reduced_cover_each_condition_once(self):
        smoke = lab.scenarios_for_batch("smoke")
        self.assertEqual([run.condition for run in smoke], list(CONDITIONS))
        self.assertEqual({run.streams for run in smoke}, {1})
        for batch in "123456":
            with self.subTest(batch=batch):
                self.assertCountEqual(lab.scenarios_for_batch(batch, reduced=True), smoke)

    def test_challenge_balances_milder_settings(self):
        scenarios = lab.scenarios_for_batch("challenge")
        self.assertEqual(Counter((run.condition, run.streams) for run in scenarios), Counter({
            (condition, streams): 3 for condition in CONDITIONS for streams in (1, 4)
        }))
        self.assertEqual({run.delay_ms for run in scenarios if run.condition == "delay"}, {12})
        self.assertEqual({run.configured_loss_pct for run in scenarios if run.condition == "loss"}, {2})
        self.assertEqual({run.rate_mbps for run in scenarios if run.condition == "bandwidth"}, {35})


class ParserTests(unittest.TestCase):
    def test_ping_uses_per_reply_median_and_packet_counts(self):
        output = ping_report([24.875] * 24 + [25.125] * 24)
        self.assertEqual(lab.parse_ping(output), (25.0, 4.0))

    def test_ping_rejects_missing_incomplete_or_unanswered_output(self):
        for output in ("", ping_report([]), ping_report([25] * 48).replace("48 received", "49 received")):
            with self.subTest(output=output.splitlines()[-1:]), self.assertRaises(lab.ProbeError):
                lab.parse_ping(output)

    def test_iperf_uses_receiver_rate_and_keeps_measured_zero_retransmissions(self):
        self.assertEqual(lab.parse_iperf(iperf_report()), (48.25, 0))

    def test_iperf_rejects_malformed_missing_or_nonfinite_measurements(self):
        for output in ("{", "{}", '{"error": "connection timed out"}', iperf_report(float("nan"))):
            with self.subTest(output=output), self.assertRaises(lab.ProbeError):
                lab.parse_iperf(output)


class ProbeLifecycleTests(unittest.TestCase):
    def test_interrupted_probe_is_killed_and_reaped_before_reraising(self):
        process = Mock()
        process.communicate.side_effect = [KeyboardInterrupt, ("", "")]
        host = Mock()
        host.popen.return_value = nullcontext(process)

        with self.assertRaises(KeyboardInterrupt):
            lab.run_in_host(host, ["ping"], timeout=5)

        self.assertEqual(process.mock_calls, [call.communicate(timeout=5), call.kill(), call.communicate()])


class CollectionTests(unittest.TestCase):
    def run_smoke(self, iperf_responses):
        topology = Mock()
        sender, receiver = Mock(), Mock()
        topology.addHost.side_effect = [sender, receiver]
        server = receiver.popen.return_value
        server.poll.return_value = None
        mininet = ModuleType("mininet.net")
        mininet.Mininet = Mock(return_value=topology)
        responses = iter(iperf_responses)

        def run_probe(host, args, timeout):
            if args[0] == "ss":
                return "LISTEN"
            if args[0] == "ping" and "-q" not in args:
                return ping_report([0.5] * 50)
            if args[0] == "iperf3":
                return next(responses)
            return ""

        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.dict("sys.modules", {"mininet.net": mininet}),
            patch("sys.argv", ["lab.py", "--batch", "smoke"]),
            patch("sys.platform", "linux"),
            patch("os.geteuid", return_value=0),
            patch("shutil.which", side_effect=lambda command: f"/usr/bin/{command}"),
            patch.object(lab, "run_in_host", side_effect=run_probe),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            status = lab.main()

        self.assertIsNone(next(responses, None))
        topology.stop.assert_called_once()
        server.terminate.assert_called_once()
        return status, stdout.getvalue(), stderr.getvalue()

    def test_transient_probe_failure_retries_and_writes_complete_csv(self):
        success = iperf_report()
        outputs = [success, '{"error": "transient failure"}', success, success, success]
        status, stdout, stderr = self.run_smoke(outputs)

        self.assertEqual(status, 0)
        csv_rows = csv.DictReader(io.StringIO(stdout))
        self.assertEqual(csv_rows.fieldnames, list(lab.CSV_COLUMNS))
        rows = list(csv_rows)
        self.assertEqual([row["condition"] for row in rows], list(CONDITIONS))
        self.assertEqual([row["run_id"] for row in rows], [f"smoke-0{n}" for n in range(1, 5)])
        self.assertEqual([float(row["receiver_mbps"]) for row in rows], [48.25] * 4)
        self.assertIn("Retrying once", stderr)

    def test_failed_retry_withholds_all_csv_even_after_a_successful_run(self):
        failure = '{"error": "connection timed out"}'
        status, stdout, stderr = self.run_smoke([iperf_report(), failure, failure])

        self.assertEqual(status, 1)
        self.assertEqual(stdout, "")
        self.assertIn("smoke-02 failed after retry", stderr)
        self.assertIn("connection timed out", stderr)


if __name__ == "__main__":
    unittest.main()
