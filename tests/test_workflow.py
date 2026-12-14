import copy
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.request import urlopen

from liveprediction.assets import SYMBOLS
from liveprediction.market import Binance
from liveprediction.predictor import command, run_codex, validate_forecast
from liveprediction.service import Engine, worker_lock
from liveprediction.store import Store, TABLE_SCHEMA, INDEXES_AND_TRIGGERS
from liveprediction.timing import HORIZON_MS, next_window_start
from liveprediction.web import make_server


FORECAST = {
    "direction": "up", "probability_up": 0.6,
    "summary": "Observed positive momentum", "counterargument": "Volume is weak",
    "news": {"status": "none_found", "summary": "No relevant recent news found"},
    "sources": [{"url": "https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT",
                 "evidence": "Recent price data", "kind": "market"}],
}
START = 1_700_000_100_000
DUE = START + HORIZON_MS


def quote(timestamp, price):
    return {"price": price, "candle": [timestamp, price, price, price, price, "1", timestamp + 999],
            "fetched_ms": timestamp + 2000}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "test.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def publish(self, run_id="one", prediction=None):
        self.store.create(run_id, None, "https://data-api.binance.vision", "test-model", "v1")
        with patch("liveprediction.store.now_ms", return_value=START - 10_000):
            self.store.prepare(run_id, prediction or FORECAST, START, {}, 1)
        with patch("liveprediction.store.now_ms", return_value=START):
            self.store.activate_ready()

    def test_full_lifecycle_uses_original_window_after_late_restart(self):
        self.publish()
        requests = []

        class FakeMarket:
            base_url = "https://data-api.binance.vision"

            def price_at(self, timestamp, symbol):
                requests.append((timestamp, symbol))
                return quote(timestamp, "100" if timestamp == START else "101")

        engine = Engine(self.store, self.temp.name, FakeMarket())
        late = DUE + 7_200_000
        with patch("liveprediction.service.now_ms", return_value=late), patch("liveprediction.store.now_ms", return_value=late):
            engine.settle_due()
            engine.settle_due()
        self.assertEqual(requests, [(START, "BTCUSDT"), (DUE, "BTCUSDT")])
        row = self.store.all_rows()[0]
        self.assertEqual((row["status"], row["correct"], row["return_pct"]), ("settled", 1, 1.0))

    def test_forecast_is_hidden_until_boundary_and_retains_exact_window_on_restart(self):
        self.store.create("ready", START, "https://data-api.binance.vision", "test", "v1")
        with patch("liveprediction.store.now_ms", return_value=START - 20_000):
            self.store.prepare("ready", FORECAST, START, {}, 1)
        self.store.recover()
        with patch("liveprediction.store.now_ms", return_value=START - 1):
            self.store.activate_ready()
        self.assertEqual(self.store.all_rows()[0]["status"], "ready")
        self.assertIsNone(self.store.public_rows()[0]["forecast_json"])
        with patch("liveprediction.store.now_ms", return_value=START):
            self.store.activate_ready()
        row = self.store.public_rows()[0]
        self.assertEqual(row["status"], "pending")
        self.assertEqual(json.loads(row["forecast_json"]), FORECAST)
        self.assertEqual((row["start_ms"], row["due_ms"], row["issued_ms"]), (START, DUE, START))
        self.assertLess(row["prepared_ms"], START)

    def test_scheduler_launches_all_assets_at_consecutive_quarter_hours(self):
        hour = START // 3_600_000 * 3_600_000
        current = [hour + 719_000]
        ticks = iter([hour + 720_000, hour + 1_620_000, hour + 2_520_000])
        slots = []
        stop = MagicMock()
        stop.is_set.side_effect = lambda: len(slots) >= 8

        def advance(_):
            current[0] = next(ticks)

        stop.wait.side_effect = advance
        pool = MagicMock()

        def submit(fn, *args):
            fn(*args)
            future = MagicMock()
            future.done.return_value = True
            return future

        pool.__enter__.return_value.submit.side_effect = submit
        engine = Engine(self.store, self.temp.name)
        with patch("liveprediction.service.now_ms", side_effect=lambda: current[0]), \
             patch("liveprediction.service.ThreadPoolExecutor", return_value=pool), \
             patch.object(engine, "predict", side_effect=lambda slot, symbol: slots.append((slot, symbol))), \
             patch.object(engine, "settle_due"):
            engine.run(stop)
        self.assertEqual(slots, [(hour + offset, symbol) for offset in (900_000, 1_800_000) for symbol in SYMBOLS])

    def test_research_receives_fixed_window_and_late_results_are_rejected(self):
        for late in (False, True):
            target = START + (HORIZON_MS if late else 0)
            market = MagicMock()
            market.base_url = "https://data-api.binance.vision"
            market.check_clock.side_effect = [target - 180_000, target + 1 if late else target - 10_000]
            engine = Engine(self.store, self.temp.name, market)
            with patch("liveprediction.service.now_ms", return_value=target - 180_000), \
                 patch("liveprediction.store.now_ms", return_value=target - 10_000), \
                 patch("liveprediction.service.run_codex", return_value=(FORECAST, {}, 120)) as research:
                run_id = engine.predict(target)
            row = next(r for r in self.store.all_rows() if r["id"] == run_id)
            self.assertEqual((row["start_ms"], row["due_ms"]), (target, target + HORIZON_MS))
            self.assertEqual(research.call_args.kwargs["window_start_ms"], target)
            self.assertEqual(research.call_args.kwargs["window_end_ms"], target + HORIZON_MS)
            self.assertEqual(row["status"], "failed" if late else "ready")
            if late:
                self.assertIsNone(row["forecast_json"])

    def test_publication_and_settlement_cannot_use_past_or_future_information(self):
        self.store.create("one", None, "https://data-api.binance.vision", "test", "v1")
        with patch("liveprediction.store.now_ms", return_value=START):
            with self.assertRaises(ValueError):
                self.store.prepare("one", FORECAST, START, {}, 1)
        with patch("liveprediction.store.now_ms", return_value=START - 10_000):
            with self.assertRaises(ValueError):
                self.store.prepare("one", FORECAST, START + 1000, {}, 1)
            self.store.prepare("one", FORECAST, START, {}, 1)
        with patch("liveprediction.store.now_ms", return_value=START):
            self.store.activate_ready()
        with self.assertRaises(ValueError):
            self.store.record_start("one", quote(START + 1000, "100"))
        self.store.record_start("one", quote(START, "100"))
        with patch("liveprediction.store.now_ms", return_value=DUE):
            with self.assertRaises(ValueError):
                self.store.settle("one", quote(DUE, "101"))
        with patch("liveprediction.store.now_ms", return_value=DUE + 2000):
            with self.assertRaises(ValueError):
                self.store.settle("one", quote(DUE + 1000, "101"))

    def test_outage_remains_pending_and_can_be_retried(self):
        self.publish()

        class BrokenMarket:
            base_url = "https://data-api.binance.vision"

            def price_at(self, timestamp, symbol):
                raise OSError("network unavailable")

        with patch("liveprediction.service.now_ms", return_value=DUE + 1000):
            Engine(self.store, self.temp.name, BrokenMarket()).settle_due()
        row = self.store.all_rows()[0]
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["correct"])
        self.assertIn("network unavailable", row["error"])

    def test_records_are_immutable_and_slots_are_unique(self):
        self.assertTrue(self.store.create("slot-one", START, "https://data-api.binance.vision", "test", "v1"))
        self.assertFalse(self.store.create("slot-two", START, "https://data-api.binance.vision", "test", "v1"))
        self.publish()
        with self.assertRaises(sqlite3.IntegrityError), self.store.connect() as db:
            db.execute("UPDATE predictions SET forecast_json='{}' WHERE id='one'")
        self.store.record_start("one", quote(START, "100"))
        with patch("liveprediction.store.now_ms", return_value=DUE + 2000):
            self.store.settle("one", quote(DUE, "101"))
        with self.assertRaises(sqlite3.IntegrityError), self.store.connect() as db:
            db.execute("UPDATE predictions SET correct=0 WHERE id='one'")

    def test_ties_failures_and_brier_have_explicit_denominators(self):
        for run_id, price in [("win", "101"), ("loss", "99"), ("tie", "100")]:
            self.publish(run_id)
            self.store.record_start(run_id, quote(START, "100"))
            with patch("liveprediction.store.now_ms", return_value=DUE + 2000):
                self.store.settle(run_id, quote(DUE, price))
        self.store.create("failed", START + HORIZON_MS, "https://data-api.binance.vision", "test", "v1")
        self.store.fail("failed", "timeout")
        report = self.store.report()
        self.assertEqual((report["total"], report["scored"], report["ties"], report["failed"]), (4, 2, 1, 1))
        self.assertEqual(report["accuracy"], 0.5)
        self.assertEqual(report["always_up_accuracy"], 0.5)
        self.assertAlmostEqual(report["brier_score"], 0.26)
        self.assertEqual(report["published_rate"], 0.75)
        self.assertLess(report["wilson_95"][0], 0.5)
        self.assertGreater(report["wilson_95"][1], 0.5)

    def test_interrupted_research_is_not_rewritten_but_pending_survives(self):
        self.publish()
        self.store.create("interrupted", None, "https://data-api.binance.vision", "test", "v1")
        self.store.recover()
        rows = {r["id"]: r for r in self.store.all_rows()}
        self.assertEqual(rows["interrupted"]["status"], "failed")
        self.assertEqual(rows["one"]["status"], "pending")

    def test_worker_exclusion(self):
        with worker_lock(self.temp.name):
            with self.assertRaises(RuntimeError), worker_lock(self.temp.name):
                pass

    def test_dashboard_returns_forecasts_but_not_tool_logs(self):
        self.publish()
        server = make_server(self.store, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            with urlopen(base + "/api/predictions") as response:
                rows = json.load(response)
            self.assertEqual(rows[0]["forecast"], FORECAST)
            self.assertNotIn("start_candle_json", rows[0])
            with urlopen(base + "/api/stats") as response:
                self.assertEqual(json.load(response)["pending"], 1)
            with urlopen(base + "/") as response:
                self.assertIn("BTC", response.read().decode())
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


class DataValidationTests(unittest.TestCase):
    def test_quarter_hour_selection_respects_full_research_lead(self):
        self.assertEqual(next_window_start(START - 180_000), START)
        self.assertEqual(next_window_start(START - 179_999), START + HORIZON_MS)
        self.assertEqual(next_window_start(START), START + HORIZON_MS)

    def test_research_prompt_targets_each_asset_and_its_market(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "fake-codex"
            binary.write_text(
                f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
                "workdir=Path(sys.argv[sys.argv.index('-C')+1])\n"
                "(workdir/'received.txt').write_text(sys.stdin.read())\n"
                f"Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text({json.dumps(FORECAST)!r})\n"
                "print('{\"type\":\"item.completed\",\"item\":{\"type\":\"web_search\"}}')\n"
            )
            binary.chmod(0o700)
            for symbol in SYMBOLS:
                archive = Path(directory) / symbol
                run_codex(archive, "2026-12-14T00:00:00Z", symbol=symbol,
                          window_start_ms=START, window_end_ms=DUE, binary=str(binary), timeout=5)
                prompt = (archive / "prompt.txt").read_text()
                self.assertIn(f"klines?symbol={symbol}", prompt)
                self.assertIn("15 分钟", prompt)
                self.assertNotIn("__SYMBOL__", prompt)
                self.assertNotIn("__ASSET__", prompt)
                for other in set(SYMBOLS) - {symbol}:
                    self.assertNotIn(other, prompt)

    def test_news_search_requires_tool_evidence_not_just_a_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "fake-codex"
            for searched in (False, True):
                event = {"type": "item.completed", "item": {"type": "web_search" if searched else "command_execution"}}
                binary.write_text(
                    f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
                    f"Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text({json.dumps(FORECAST)!r})\n"
                    f"print({json.dumps(event)!r})\n"
                )
                binary.chmod(0o700)
                kwargs = dict(window_start_ms=START, window_end_ms=DUE, binary=str(binary), timeout=5)
                if searched:
                    result, _, _ = run_codex(Path(directory) / "archive", "2026-12-14T00:00:00Z", **kwargs)
                    self.assertEqual(result, FORECAST)
                else:
                    with self.assertRaisesRegex(ValueError, "required live news search"):
                        run_codex(Path(directory) / "archive", "2026-12-14T00:00:00Z", **kwargs)

    def test_research_timeout_terminates_the_process(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "fake-codex"
            binary.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
            binary.chmod(0o700)
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                run_codex(Path(directory) / "archive", "2026-12-14T00:00:00Z",
                          window_start_ms=START, window_end_ms=DUE, binary=str(binary), timeout=0.2)
            self.assertLess(time.monotonic() - started, 5)

    def test_invalid_forecasts_are_rejected(self):
        for probability in [True, float("nan"), float("inf"), -0.1, 1.1]:
            value = copy.deepcopy(FORECAST)
            value["probability_up"] = probability
            with self.assertRaises(ValueError):
                validate_forecast(value)
        for key, value in [("direction", "down"), ("sources", []), ("summary", "")]:
            forecast = copy.deepcopy(FORECAST)
            forecast[key] = value
            with self.assertRaises(ValueError):
                validate_forecast(forecast)
        forecast = copy.deepcopy(FORECAST)
        forecast["sources"][0]["url"] = "javascript:alert(1)"
        with self.assertRaises(ValueError):
            validate_forecast(forecast)
        forecast = copy.deepcopy(FORECAST)
        forecast["news"]["status"] = "found"
        with self.assertRaisesRegex(ValueError, "without a news source"):
            validate_forecast(forecast)

    def test_market_rejects_wrong_or_unfinished_candles(self):
        market = Binance()
        with patch.object(market, "server_time", return_value=START):
            with self.assertRaises(ValueError):
                market.price_at(START)
        with patch.object(market, "server_time", return_value=START + 5000), patch.object(market, "get", return_value=[quote(START + 1000, "100")["candle"]]):
            with self.assertRaises(ValueError):
                market.price_at(START)

    def test_codex_enables_live_web_and_network_without_shell_interpolation(self):
        args = command("codex", Path("/tmp/space directory"), Path("/tmp/schema.json"), Path("/tmp/out.json"))
        self.assertIn('web_search="live"', args)
        self.assertIn("sandbox_workspace_write.network_access=true", args)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", args)
        self.assertIn("/tmp/space directory", args)


class MultiAssetTests(unittest.TestCase):
    setUp = WorkflowTests.setUp
    tearDown = WorkflowTests.tearDown

    def test_four_researchers_overlap_and_one_failure_is_isolated(self):
        barrier = threading.Barrier(4, timeout=3)
        calls = []
        market = MagicMock()
        market.base_url = "https://data-api.binance.vision"
        market.check_clock.return_value = START - 180_000

        def research(archive, utc_time, **kwargs):
            calls.append((archive, kwargs))
            barrier.wait()
            if kwargs["symbol"] == "ETHUSDT":
                raise RuntimeError("Simulated one-asset outage")
            return FORECAST, {}, 1

        engine = Engine(self.store, self.temp.name, market)
        with patch("liveprediction.service.now_ms", return_value=START - 180_000), \
             patch("liveprediction.store.now_ms", return_value=START - 10_000), \
             patch("liveprediction.service.run_codex", side_effect=research):
            ids = engine.predict_batch(START)
            self.assertIsNone(engine.predict(START, "BTCUSDT"))
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual(len({str(path) for path, _ in calls}), 4)
        self.assertEqual({args["symbol"] for _, args in calls}, set(SYMBOLS))
        for row in self.store.all_rows():
            self.assertEqual((row["start_ms"], row["due_ms"]), (START, DUE))
            self.assertEqual(row["status"], "failed" if row["symbol"] == "ETHUSDT" else "ready")

    def test_statistics_and_reference_prices_are_separate_for_each_asset(self):
        endings = dict(zip(SYMBOLS, ("101", "99", "100", "102")))
        for symbol in SYMBOLS:
            self.store.create(symbol, START, "https://data-api.binance.vision", "test", "v2", symbol)
            with patch("liveprediction.store.now_ms", return_value=START - 10_000):
                self.store.prepare(symbol, FORECAST, START, {}, 1)
        requests = []

        class Market:
            base_url = "https://data-api.binance.vision"

            def price_at(self, timestamp, symbol):
                requests.append((symbol, timestamp))
                return quote(timestamp, "100" if timestamp == START else endings[symbol])

        with patch("liveprediction.store.now_ms", return_value=DUE + 2000), \
             patch("liveprediction.service.now_ms", return_value=DUE + 2000):
            Engine(self.store, self.temp.name, Market()).settle_due()
        self.assertEqual(set(requests), {(s, t) for s in SYMBOLS for t in (START, DUE)})
        self.store.create("pending-eth", DUE, "https://data-api.binance.vision", "test", "v2", "ETHUSDT")
        self.store.create("failed-doge", DUE, "https://data-api.binance.vision", "test", "v2", "DOGEUSDT")
        self.store.fail("failed-doge", "timeout")
        report = self.store.report()
        metrics = report["by_symbol"]
        self.assertEqual(report["horizon_minutes"], 15)
        self.assertEqual(metrics["BTCUSDT"]["accuracy"], 1)
        self.assertEqual(metrics["ETHUSDT"]["accuracy"], 0)
        self.assertEqual(metrics["ETHUSDT"]["pending"], 1)
        self.assertIsNone(metrics["SOLUSDT"]["accuracy"])
        self.assertEqual((metrics["SOLUSDT"]["ties"], metrics["SOLUSDT"]["scored"]), (1, 0))
        self.assertEqual(metrics["DOGEUSDT"]["accuracy"], 1)
        self.assertEqual(metrics["DOGEUSDT"]["failed"], 1)
        self.assertAlmostEqual(metrics["BTCUSDT"]["brier_score"], 0.16)
        self.assertAlmostEqual(metrics["ETHUSDT"]["brier_score"], 0.36)

    def test_busy_asset_does_not_block_other_assets_next_quarter(self):
        current = [START - 180_000]
        stop = MagicMock()
        ticks = [0]
        stop.is_set.side_effect = lambda: ticks[0] >= 2

        def advance(_):
            ticks[0] += 1
            current[0] += HORIZON_MS

        stop.wait.side_effect = advance
        pool = MagicMock()
        calls = []

        def submit(fn, slot, symbol):
            calls.append((slot, symbol))
            future = MagicMock()
            future.done.return_value = symbol != "ETHUSDT"
            return future

        pool.__enter__.return_value.submit.side_effect = submit
        engine = Engine(self.store, self.temp.name)
        with patch("liveprediction.service.now_ms", side_effect=lambda: current[0]), \
             patch("liveprediction.service.ThreadPoolExecutor", return_value=pool), \
             patch.object(engine, "settle_due"):
            engine.run(stop)
        self.assertEqual(len(calls), 7)
        self.assertEqual({s for t, s in calls if t == DUE}, set(SYMBOLS) - {"ETHUSDT"})
        row = self.store.all_rows()[0]
        self.assertEqual((row["symbol"], row["start_ms"], row["status"]), ("ETHUSDT", DUE, "failed"))

    def test_migration_preserves_old_outcomes_and_pending_windows(self):
        path = Path(self.temp.name) / "legacy.sqlite3"
        old_schema = TABLE_SCHEMA.replace("slot_ms INTEGER,", "slot_ms INTEGER UNIQUE,")
        old_schema = old_schema.replace("error TEXT,\n    UNIQUE(symbol, slot_ms)", "error TEXT")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(old_schema)
            for statement in INDEXES_AND_TRIGGERS:
                db.execute(statement)
            for index, status in enumerate(("settled", "pending", "ready")):
                start = START + index * 600_000
                db.execute(
                    "INSERT INTO predictions (id,slot_ms,created_ms,status,source,model,prompt_version,"
                    "prepared_ms,issued_ms,start_ms,due_ms,forecast_json,start_price,end_price,"
                    "actual_direction,correct,settled_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (status, start, start-180_000, status, "https://data-api.binance.vision", "old-model", "old-prompt",
                     start-10_000, None if status == "ready" else start, start, start+600_000,
                     json.dumps(FORECAST), "100" if status != "ready" else None,
                     "101" if status == "settled" else None, "up" if status == "settled" else None,
                     1 if status == "settled" else None, start+601_000 if status == "settled" else None),
                )
            db.row_factory = sqlite3.Row
            before = {r["id"]: dict(r) for r in db.execute("SELECT * FROM predictions")}
        migrated = Store(path)
        self.assertEqual({r["id"]: r for r in migrated.all_rows()}, before)
        self.assertEqual(migrated.report()["legacy_total"], 3)
        self.assertEqual(migrated.report()["by_symbol"]["BTCUSDT"]["scored"], 0)
        self.assertTrue(migrated.create("new-eth", START, "https://data-api.binance.vision", "new", "v2", "ETHUSDT"))
        self.assertFalse(migrated.create("duplicate-btc", START, "https://data-api.binance.vision", "new", "v2"))
        with self.assertRaises(sqlite3.IntegrityError), migrated.connect() as db:
            db.execute("UPDATE predictions SET correct=0 WHERE id='settled'")
        with self.assertRaises(sqlite3.IntegrityError), migrated.connect() as db:
            db.execute("UPDATE predictions SET due_ms=0 WHERE id='pending'")
        # Reopening is idempotent; old ready/pending predictions still settle at
        # their original ten-minute boundaries, even after a late restart.
        migrated = Store(path)
        market = MagicMock()
        market.base_url = "https://data-api.binance.vision"
        market.price_at.side_effect = lambda timestamp, symbol: quote(timestamp, "102")
        with patch("liveprediction.service.now_ms", return_value=START+3_000_000), \
             patch("liveprediction.store.now_ms", return_value=START+3_000_000):
            Engine(migrated, self.temp.name, market).settle_due()
        rows = {r["id"]: r for r in migrated.all_rows()}
        self.assertEqual(rows["settled"], before["settled"])
        self.assertEqual(rows["pending"]["due_ms"], before["pending"]["due_ms"])
        self.assertEqual(rows["ready"]["due_ms"], before["ready"]["due_ms"])
        self.assertEqual((rows["pending"]["status"], rows["ready"]["status"]), ("settled", "settled"))
        self.assertEqual(migrated.report()["by_symbol"]["BTCUSDT"]["scored"], 0)


if __name__ == "__main__":
    unittest.main()
