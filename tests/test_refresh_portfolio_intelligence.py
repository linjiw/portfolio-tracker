import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import refresh_portfolio_intelligence as refresh


def dashboard(path, summary):
    path.write_text(
        "<script>const DATA = " + json.dumps({"summary": summary}) + ";</script>",
        encoding="utf-8",
    )


class RefreshPortfolioIntelligenceTests(unittest.TestCase):
    def test_newest_uses_mtime_across_supported_patterns(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = root / "Accounts_History.csv"
            new = root / "History_for_Account_X.csv"
            old.write_text("old", encoding="utf-8")
            new.write_text("new", encoding="utf-8")
            old.touch()
            os.utime(old, (1, 1))
            os.utime(new, (2, 2))
            got = refresh.newest(td, ["Accounts_History*.csv", "History_for_Account*.csv"])
        self.assertEqual(got, str(new))

    def test_analysis_as_of_comes_from_completed_dashboard_close(self):
        payload = {"summary": {"priceAsOf": "2026-07-16"}}
        self.assertEqual(
            refresh.derive_analysis_as_of(payload, dt.date(2026, 7, 17)),
            "2026-07-16",
        )

    def test_analysis_as_of_rejects_missing_invalid_or_later_dashboard_date(self):
        cases = [
            ({"summary": {}}, "must be an ISO date"),
            ({"summary": {"priceAsOf": "July 16, 2026"}}, "must be an ISO date"),
            ({"summary": {"priceAsOf": "2026-07-16 "}}, "ISO date"),
            ({"summary": {"priceAsOf": "2026-07-18"}}, "after requested --as-of"),
        ]
        for payload, message in cases:
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(RuntimeError, message):
                    refresh.derive_analysis_as_of(payload, dt.date(2026, 7, 17))

    def test_telegram_mode_always_enables_market_sentinel_news(self):
        self.assertEqual(
            refresh.market_sentinel_news_args(
                include_news=False, telegram=True,
            ),
            [],
        )
        self.assertEqual(
            refresh.market_sentinel_news_args(
                include_news=False, telegram=False,
            ),
            ["--no-news"],
        )

    def test_only_normal_full_refresh_enables_valuation_network_requests(self):
        self.assertEqual(
            refresh.portfolio_valuation_network_args(no_fetch=False),
            ["--allow-network"],
        )
        self.assertEqual(
            refresh.portfolio_valuation_network_args(no_fetch=True),
            [],
        )

    def test_main_uses_dashboard_close_for_market_date_dependent_producers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            output = root / "output"
            portfolio = root / "Portfolio_Positions.csv"
            history = root / "Accounts_History.csv"
            portfolio.write_text("positions", encoding="utf-8")
            history.write_text("history", encoding="utf-8")
            requested = dt.date.today()
            completed_close = requested - dt.timedelta(days=1)
            commands = {}

            def fake_command(run, name, command, *, required=True):
                cmd = [str(part) for part in command]
                commands[name] = cmd
                if name == "broker_sync_and_gate":
                    staged = Path(cmd[cmd.index("--out") + 1])
                    dashboard(staged, {"priceMode": "broker-exact", "numHeld": 1})
                elif name in {"initial_mark_to_market", "final_cached_render"}:
                    staged = Path(cmd[cmd.index("--out") + 1])
                    dashboard(staged, {
                        "priceMode": "mark-to-market",
                        "priceAsOf": completed_close.isoformat(),
                        "freshPriceSymbols": ["QQQ"],
                        "stalePriceSymbols": {},
                        "missingPriceSymbols": [],
                        "marketValue": 100,
                        "unrealized": 5,
                        "accountNetWorth": 105,
                        "numHeld": 1,
                    })
                run.manifest["steps"].append({"name": name, "status": "ok"})
                run.write_manifest()
                return True

            patches = (
                mock.patch.object(refresh, "OUTPUT", output),
                mock.patch.object(refresh, "DASHBOARD", output / "portfolio_dashboard.html"),
                mock.patch.object(refresh, "RUN_ROOT", output / "refresh_runs"),
                mock.patch.object(refresh, "LATEST_MANIFEST", output / "latest_refresh_manifest.json"),
                mock.patch.object(refresh, "LOCK_PATH", output / ".portfolio_refresh.lock"),
                mock.patch.object(refresh.RefreshRun, "command", fake_command),
            )
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                result = refresh.main([
                    "--input-dir", str(root),
                    "--portfolio", str(portfolio),
                    "--history", str(history),
                    "--as-of", requested.isoformat(),
                ])
                manifest = json.loads(
                    (output / "latest_refresh_manifest.json").read_text(encoding="utf-8")
                )

        self.assertEqual(result, 0)
        self.assertEqual(manifest["asOf"], requested.isoformat())
        self.assertEqual(manifest["analysisAsOf"], completed_close.isoformat())
        for name in (
            "financial_status", "portfolio_valuation", "memory_flow", "memory_leverage",
            "usd_liquidity", "close_vs_intraday",
        ):
            cmd = commands[name]
            self.assertEqual(cmd[cmd.index("--as-of") + 1], completed_close.isoformat())
        self.assertEqual(
            commands["memory_flow"][commands["memory_flow"].index("--korea-lookback-days") + 1],
            "190",
        )
        self.assertEqual(
            commands["memory_flow"][commands["memory_flow"].index("--naver-pages") + 1],
            "8",
        )
        command_order = list(commands)
        self.assertLess(command_order.index("financial_status"), command_order.index("portfolio_valuation"))
        self.assertLess(command_order.index("company_deep_dives"), command_order.index("portfolio_valuation"))
        self.assertLess(command_order.index("portfolio_valuation"), command_order.index("final_cached_render"))
        self.assertLess(command_order.index("memory_flow"), command_order.index("memory_leverage"))
        self.assertLess(command_order.index("memory_leverage"), command_order.index("final_cached_render"))
        self.assertIn("--allow-non-point-in-time", commands["financial_status"])
        self.assertIn("--allow-network", commands["portfolio_valuation"])
        valuation_output = Path(
            commands["portfolio_valuation"][commands["portfolio_valuation"].index("--output") + 1]
        )
        self.assertEqual(valuation_output, output / "portfolio_valuation.json")
        for name in ("initial_mark_to_market", "final_cached_render"):
            cmd = commands[name]
            self.assertEqual(cmd[cmd.index("--as-of") + 1], requested.isoformat())

    def test_publish_rejects_stale_held_prices(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staged = root / "staged.html"
            target = root / "portfolio_dashboard.html"
            dashboard(staged, {
                "priceMode": "mark-to-market",
                "stalePriceSymbols": {"QQQ": "2026-07-08"},
                "missingPriceSymbols": [],
            })
            run = refresh.RefreshRun.__new__(refresh.RefreshRun)
            run.manifest = {"allowStalePrices": False}
            run.write_manifest = lambda: None
            with mock.patch.object(refresh, "DASHBOARD", target):
                with self.assertRaisesRegex(RuntimeError, "stale"):
                    run.publish_dashboard(staged, "test", require_fresh=True)
            self.assertTrue(staged.exists())

    def test_publish_atomically_promotes_fresh_dashboard(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staged = root / "staged.html"
            target = root / "portfolio_dashboard.html"
            dashboard(staged, {
                "priceMode": "mark-to-market", "priceAsOf": "2026-07-09",
                "freshPriceSymbols": ["QQQ"], "stalePriceSymbols": {},
                "missingPriceSymbols": [], "marketValue": 100, "numHeld": 1,
            })
            run = refresh.RefreshRun.__new__(refresh.RefreshRun)
            run.manifest = {"allowStalePrices": False}
            run.write_manifest = lambda: None
            with mock.patch.object(refresh, "DASHBOARD", target):
                payload = run.publish_dashboard(staged, "test", require_fresh=True)
            self.assertFalse(staged.exists())
            self.assertTrue(target.exists())
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(payload["summary"]["priceAsOf"], "2026-07-09")

    def test_inspect_keeps_canonical_dashboard_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staged = root / "broker-stage.html"
            target = root / "portfolio_dashboard.html"
            dashboard(staged, {"priceMode": "broker-exact", "numHeld": 1})
            target.write_text("last-known-good-current-prices", encoding="utf-8")
            run = refresh.RefreshRun.__new__(refresh.RefreshRun)
            run.manifest = {"allowStalePrices": False}
            run.write_manifest = lambda: None
            with mock.patch.object(refresh, "DASHBOARD", target):
                run.inspect_dashboard(staged, "broker_verified", require_fresh=False)
            self.assertTrue(staged.exists())
            self.assertEqual(target.read_text(encoding="utf-8"), "last-known-good-current-prices")

    def test_command_timeout_is_recorded_and_nonrequired_step_returns_false(self):
        with tempfile.TemporaryDirectory() as td:
            run = refresh.RefreshRun.__new__(refresh.RefreshRun)
            run.step_timeout_seconds = 1.0
            run.log_path = Path(td) / "run.log"
            run.manifest = {"steps": []}
            run.redactions = []
            run.write_manifest = lambda: None
            with mock.patch.object(
                    refresh.subprocess, "run",
                    side_effect=refresh.subprocess.TimeoutExpired(
                        ["job"], 1, output=b"partial\xff", stderr=b"provider stalled")):
                ok = run.command("slow", ["job"], required=False)
            self.assertFalse(ok)
            self.assertTrue(run.manifest["steps"][0]["timedOut"])
            self.assertEqual(run.manifest["steps"][0]["returnCode"], 124)
            self.assertIn("partial", run.manifest["steps"][0]["stdoutTail"])

    def test_atomic_json_uses_private_permissions(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "private" / "manifest.json"
            refresh.atomic_json(target, {"ok": True})
            self.assertEqual(target.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_scrub_redacts_sensitive_paths(self):
        run = refresh.RefreshRun.__new__(refresh.RefreshRun)
        run.redactions = [
            ("/Users/example/Downloads/Portfolio.csv", "<portfolio-export>"),
            ("/Users/example/repo", "<repo>"),
        ]
        text = run.scrub("read /Users/example/Downloads/Portfolio.csv from /Users/example/repo")
        self.assertEqual(text, "read <portfolio-export> from <repo>")


if __name__ == "__main__":
    unittest.main()
