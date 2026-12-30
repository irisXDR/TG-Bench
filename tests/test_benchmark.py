import base64
import contextlib
from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from xml.etree import ElementTree

import benchmark
import bootstrap_bot
import report


def session_string(bot, api_id=123, legacy=False):
    if legacy:
        data = struct.pack(">B?256sQ?", 2, False, bytes(range(256)), 2345 + bot, bot)
    else:
        data = struct.pack(">BI?256sQ?", 2, api_id, False, bytes(range(256)), 2345 + bot, bot)
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def premium_credentials():
    return benchmark.read_credentials({
        "TG_API_ID": "123",
        "TG_API_HASH": "0" * 32,
        "TG_PREMIUM_SESSION": session_string(False),
        "TG_BENCH_CHAT_ID": "-123",
    })


def credentials():
    config = premium_credentials()
    return replace(config, sessions={
        **config.sessions, "bot": benchmark.parse_session(session_string(True), 123, True),
    })


class SessionTests(unittest.TestCase):
    def test_gogram_interop_shape_and_key_id(self):
        sess = benchmark.parse_session(session_string(True, legacy=True), 123, True)
        encoded = benchmark.gogram_session(sess, 123)
        self.assertTrue(encoded.startswith("1BvE"))
        encoded = encoded[4:]
        data = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        self.assertEqual(base64.b64decode(data["key"]), bytes(range(256)))
        self.assertEqual(base64.b64decode(data["hash"]), hashlib.sha1(bytes(range(256))).digest()[12:])
        self.assertEqual((data["dc_id"], data["ip_addr"], data["app_id"]), (2, "149.154.167.51:443", 123))
        self.assertEqual(sess.portable, session_string(True))

    def test_wrong_account_kind_is_rejected(self):
        with self.assertRaises(ValueError):
            benchmark.parse_session(session_string(True), 123, False)

    def test_embedded_api_id_does_not_need_to_match(self):
        sess = benchmark.parse_session(session_string(False, api_id=456), 123, False)
        self.assertEqual(sess.user_id, 2345)
        self.assertEqual(sess.portable, session_string(False, api_id=123))

    def test_environment_only_passes_the_selected_session(self):
        config = credentials()
        with patch.dict("os.environ", {"GITHUB_TOKEN": "example", "TG_BOT_TOKEN": "example"}):
            for library, key in [("gogram", "TG_GOGRAM_SESSION"), ("grammers", "TG_AUTH_KEY_HEX"),
                                 ("auragram", "TG_SESSION"), ("miniproto", "TG_SESSION")]:
                with self.subTest(library=library):
                    env = config.adapter_env(library, "premium")
                    self.assertEqual({key} & env.keys(), {key})
                    self.assertEqual(env["TG_ACCOUNT_ID"], "2345")
                    self.assertNotIn("TG_BOT_TOKEN", env)
                    self.assertNotIn("GITHUB_TOKEN", env)

    def test_bot_token_bootstrap_uses_private_input_and_reuses_the_session(self):
        config = premium_credentials()
        self.assertEqual(set(config.sessions), {"premium"})
        token, bot_id = benchmark.read_bot_token({"TG_BOT_TOKEN": "2346:fake-token"})
        stdout = benchmark.BOT_SESSION_PREFIX + session_string(True).encode("ascii") + b"\n"
        with patch.object(benchmark.subprocess, "run", return_value=SimpleNamespace(stdout=stdout)) as run:
            result = benchmark.bootstrap_bot(config, token, bot_id, Path("bin"), Path("work"))
        args, kwargs = run.call_args
        self.assertNotIn(token, args[0])
        self.assertEqual(kwargs["input"], token.encode("ascii"))
        self.assertNotIn("TG_BOT_TOKEN", kwargs["env"])
        self.assertNotIn("TG_SESSION", kwargs["env"])
        self.assertTrue(kwargs["capture_output"])
        self.assertIs(result.sessions["premium"], config.sessions["premium"])
        self.assertEqual(result.adapter_env("auragram", "bot")["TG_SESSION"], session_string(True))
        self.assertEqual(result.adapter_env("grammers", "bot")["TG_ACCOUNT_ID"], "2346")

    def test_bootstrap_rejects_wrong_identity_and_suppresses_child_diagnostics(self):
        config = premium_credentials()
        with patch.object(benchmark.subprocess, "run", return_value=SimpleNamespace(
            stdout=benchmark.BOT_SESSION_PREFIX + session_string(True).encode("ascii"),
        )):
            with self.assertRaisesRegex(benchmark.SetupError, "TG_BOT_TOKEN"):
                benchmark.bootstrap_bot(config, "1111:fake-token", 1111, Path("bin"), Path("work"))
        failure = subprocess.CalledProcessError(1, ["bootstrap"], stderr=b"private synthetic diagnostic")
        with patch.object(benchmark.subprocess, "run", side_effect=failure):
            with self.assertRaises(benchmark.SetupError) as caught:
                benchmark.bootstrap_bot(config, "2346:fake-token", 2346, Path("bin"), Path("work"))
        self.assertNotIn("private synthetic diagnostic", str(caught.exception))


class BotLoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_exports_only_the_expected_bot_and_disconnects(self):
        client = SimpleNamespace(
            connect=AsyncMock(return_value=False),
            sign_in_bot=AsyncMock(return_value=SimpleNamespace(id=2346, is_bot=True)),
            export_session_string=AsyncMock(return_value=session_string(True)),
            disconnect=AsyncMock(),
        )
        self.assertEqual(await bootstrap_bot.export_bot_session(client, "2346:fake-token"), session_string(True))
        client.sign_in_bot.assert_awaited_once_with("2346:fake-token")
        client.export_session_string.assert_awaited_once()
        client.disconnect.assert_awaited_once()
        client.export_session_string.reset_mock()
        client.disconnect.reset_mock()
        client.sign_in_bot.return_value.id = 2347
        with self.assertRaisesRegex(RuntimeError, "identity mismatch"):
            await bootstrap_bot.export_bot_session(client, "2346:fake-token")
        client.export_session_string.assert_not_awaited()
        client.disconnect.assert_awaited_once()


class MatrixTests(unittest.TestCase):
    def simulate(self, overrides=None):
        now = 0
        attempts = []
        saved = {}
        overrides = overrides or {}

        def sleep(seconds):
            nonlocal now
            now += seconds

        def adapter(library, direction, mode, path, message_id, _creds, _bin, _work, result):
            nonlocal now
            key = (mode, library, direction)
            attempts.append((key, now))
            now += 7
            behavior = overrides.get(key)
            if behavior == "long_wait":
                result.status = "flood_wait"
                result.reported_wait_s = 900
                return None
            if behavior == "upload_failure":
                result.status = "failed"
                return None
            result.status = "ok"
            result.elapsed_s = 5
            if direction == "upload":
                saved[mode, library] = (len(saved) + 1, path.read_bytes())
                return saved[mode, library][0]
            uploaded_id, payload = saved[mode, library]
            self.assertEqual(message_id, uploaded_id)
            path.write_bytes(bytes(len(payload)) if behavior == "corrupt" else payload)
            return uploaded_id

        with tempfile.TemporaryDirectory() as directory, patch.object(benchmark, "CLOCK", lambda: now):
            root = Path(directory)
            with contextlib.redirect_stdout(io.StringIO()):
                results = benchmark.execute(credentials(), root, root, run=adapter, sleep=sleep,
                                            sizes={"bot": 17, "premium": 29})
        return results, attempts

    def test_all_twenty_slots_are_serial_and_cooldown_applies_to_each_operation(self):
        results, attempts = self.simulate()
        self.assertEqual(len(results), 20)
        self.assertEqual(len(attempts), 20)
        self.assertEqual(
            attempts,
            [
                ((mode, library, direction), i * 307)
                for i, (mode, library, direction) in enumerate(benchmark.schedule())
            ],
        )
        self.assertEqual(attempts[0][0], ("bot", "auragram", "upload"))
        self.assertEqual(attempts[10][0], ("premium", "miniproto", "upload"))
        verified = [row for row in results if row.sha256_verified is True]
        self.assertEqual(len(verified), 10)
        self.assertAlmostEqual(verified[0].mib_s, 17 / (1 << 20) / 5)

    def test_failed_upload_and_corrupt_download_do_not_generate_scores(self):
        results, attempts = self.simulate({
            ("bot", "auragram", "upload"): "upload_failure",
            ("bot", "gogram", "download"): "corrupt",
        })
        self.assertEqual(len(attempts), 19)
        self.assertEqual(attempts[1], (("bot", "gogram", "upload"), 307))
        self.assertEqual(results[1].status, "skipped_no_upload")
        self.assertEqual(results[3].status, "integrity_error")
        self.assertIsNone(results[3].mib_s)
        self.assertIs(results[3].sha256_verified, False)

    def test_long_server_wait_quarantines_affected_account(self):
        results, attempts = self.simulate({("bot", "auragram", "upload"): "long_wait"})
        self.assertEqual(len(attempts), 11)
        self.assertEqual(attempts[1], (("premium", "miniproto", "upload"), 307))
        self.assertTrue(all(row.status == "skipped_long_flood_wait" for row in results[1:10]))

    def test_report_does_not_plot_integrity_failures_or_unknown_floods_as_zero(self):
        from dataclasses import asdict

        results, _ = self.simulate({("bot", "gogram", "download"): "corrupt"})
        results[0].idle = benchmark.PhaseMetrics(5, 0.025, 0.5, 30)
        results[0].transfer = benchmark.PhaseMetrics(5, 7, 140, 91)
        data = {"results": [asdict(row) for row in results],
                "clients": benchmark.CLIENTS, "finished_at_utc": "2026-01-01T00:00:00+00:00"}
        indexed = report.index_results(data)
        readme = report.section(data, indexed)
        self.assertIn("integrity error", readme)
        self.assertIn("/ n/a", readme)
        self.assertIn("0.5% / 30.0 MiB | 140.0% / 91.0 MiB", readme)
        chart = report.chart(data, indexed)
        svg = ElementTree.fromstring(chart)
        self.assertEqual(svg.tag, "{http://www.w3.org/2000/svg}svg")
        labels = [node.text for node in svg.findall(".//{http://www.w3.org/2000/svg}text")]
        self.assertIn("Idle before download", labels)
        self.assertEqual(labels.count("Higher is better"), 2)
        self.assertEqual(labels.count("Lower is better"), 4)
        self.assertGreaterEqual(labels.count("miniproto"), 20)
        self.assertIn("Lowest: Auragram", labels)
        self.assertIn("Highest: Auragram", labels)
        data["results"][3]["status"] = "ok"
        with self.assertRaisesRegex(ValueError, "unverified"):
            report.index_results(data)

    def test_chart_extremes_ignore_missing_values_and_keep_ties(self):
        names = ("Auragram", "gogram", "grammers", "PyroBlack", "miniproto")
        self.assertEqual(report.measured_extremes(names, (0, None, 5, 5, 2)),
                         ("Auragram", "grammers, PyroBlack"))
        self.assertEqual(report.measured_extremes(names, (None,) * 5), ("n/a", "n/a"))


class AdapterProtocolTests(unittest.TestCase):
    def test_requires_same_download_id_and_rejects_untrusted_metric_numbers(self):
        def packet(elapsed, message_id):
            return benchmark.RESULT_PREFIX + json.dumps(
                {"elapsed_s": elapsed, "message_id": message_id, "flood_waits": 0},
            ).encode()

        self.assertEqual(benchmark.parse_adapter_output(packet(1.25, 7), "download", 7),
                         (1.25, 7, 0, None))
        for item in (packet(float("inf"), 7), packet(1.25, 8), packet(True, 7)):
            with self.assertRaises(ValueError):
                benchmark.parse_adapter_output(item, "download", 7)

    def test_phase_uses_cpu_delta_and_highest_rss_within_its_own_window(self):
        S = benchmark.Sample
        idle = benchmark.PhaseWindow(S(1, 8, 30))
        idle.record(S(3, 8.02, 35))
        boundary = S(6, 8.05, 31)
        self.assertAlmostEqual(idle.finish(boundary).cpu_pct, 1)
        self.assertEqual(idle.finish(boundary).peak_rss_mib, 35)
        transfer = benchmark.PhaseWindow(boundary)
        transfer.record(S(7, 9, 90))
        measured = transfer.finish(S(8, 11, 40))
        self.assertAlmostEqual(measured.cpu_pct, 147.5)
        self.assertEqual(measured.peak_rss_mib, 90)

    @unittest.skipUnless(sys.platform == "linux" and Path("/proc/self/stat").exists(), "requires Linux /proc")
    def test_process_metrics_are_collected_without_exposing_adapter_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            binary = path / "tgbench-auragram"
            binary.write_text(
                "#!/bin/sh\n"
                "printf 'private synthetic diagnostic\\n' >&2\n"
                "printf 'TG_BENCH_PHASE\\tready\\n'\n"
                "read -r ack || exit 1\n"
                "printf 'TG_BENCH_PHASE\\tdone\\n'\n"
                "read -r ack || exit 1\n"
                """printf 'TG_BENCH_RESULT\\t{"message_id":91,"elapsed_s":0.25}\\n'\n""",
                encoding="ascii",
            )
            binary.chmod(0o700)
            work = path / "work"
            work.mkdir()
            row = benchmark.Result("auragram", "bot", "upload", 12)
            with contextlib.redirect_stdout(io.StringIO()) as output, patch.object(benchmark, "IDLE_S", 0.03):
                msg = benchmark.run_adapter("auragram", "upload", "bot", path / "payload",
                                            0, credentials(), path, work, row)
            self.assertEqual(msg, 91)
            self.assertEqual(row.status, "ok")
            self.assertGreaterEqual(row.idle.seconds, 0.025)
            self.assertGreater(row.idle.peak_rss_mib, 0)
            self.assertGreater(row.transfer.peak_rss_mib, 0)
            self.assertNotIn("private synthetic diagnostic", output.getvalue())


if __name__ == "__main__":
    unittest.main()
