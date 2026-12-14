import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from liveprediction.assets import SYMBOLS
from liveprediction.public import public_snapshot
from liveprediction.service import Engine
from liveprediction.store import Store
from liveprediction.timing import HORIZON_MS
from test_workflow import FORECAST, START, quote


class CoinBaselineTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "predictions.sqlite3"
        self.store = Store(self.path)

    def tearDown(self):
        self.directory.cleanup()

    def create(self, run_id, symbol="BTCUSDT", start=START, direction="up", failed=False, baseline=True):
        with patch("liveprediction.store.now_ms", return_value=start - 180000), \
             patch("liveprediction.store.toss_coin", return_value=direction):
            self.store.create(run_id, start, "https://data-api.binance.vision", "test", "v1", symbol)
            if baseline:
                self.store.prepare_coin(run_id, start - 180000)
            if failed:
                self.store.fail(run_id, "Model unavailable")
            else:
                self.store.prepare(run_id, copy.deepcopy(FORECAST), start, {}, 1)

    def test_independent_tosses_are_locked_once_and_hidden_until_the_window(self):
        with patch("liveprediction.store.now_ms", return_value=START - 180000), \
             patch("liveprediction.baseline.secrets.randbits", side_effect=[1, 0, 1, 0]) as random_bit:
            for symbol in SYMBOLS:
                self.store.create(symbol, START, "https://data-api.binance.vision", "test", "v1", symbol)
                self.assertTrue(self.store.prepare_coin(symbol, START - 180000))
                self.assertFalse(self.store.prepare_coin(symbol, START - 180000))
            self.assertEqual(random_bit.call_count, 4)
            for call in random_bit.call_args_list:
                self.assertEqual(call.args, (1,))
        expected = dict(zip(SYMBOLS, ("up", "down", "up", "down")))
        self.assertEqual({r["symbol"]: r["direction"] for r in self.store.coin_rows()}, expected)
        self.store = Store(self.path)
        self.store.recover()
        for row in public_snapshot(self.store)["predictions"]:
            self.assertIsNone(row["coin_flip"]["direction"])
        with patch("liveprediction.store.now_ms", return_value=START):
            self.store.activate_ready()
        for row in public_snapshot(self.store)["predictions"]:
            self.assertEqual(row["coin_flip"]["direction"], expected[row["symbol"]])
        for change in ("direction='down'", "start_ms=0", "created_ms=0", "issued_ms=0"):
            with self.assertRaises(sqlite3.IntegrityError), self.store.connect() as db:
                db.execute(f"UPDATE coin_flips SET {change} WHERE id='BTCUSDT'")
        with self.assertRaises(sqlite3.IntegrityError), self.store.connect() as db:
            db.execute("DELETE FROM coin_flips WHERE id='BTCUSDT'")

    def test_late_or_historical_tosses_are_rejected_without_drawing_again(self):
        self.store.create("late", START, "https://data-api.binance.vision", "test", "v1")
        for local_time, server_time in [(START - 4999, START - 4999), (START - 180000, START)]:
            with patch("liveprediction.store.now_ms", return_value=local_time), \
                 patch("liveprediction.store.toss_coin") as toss:
                with self.assertRaisesRegex(ValueError, "Too late"):
                    self.store.prepare_coin("late", server_time)
                toss.assert_not_called()
        self.assertEqual(self.store.coin_rows(), [])
        self.assertIsNone(public_snapshot(self.store)["predictions"][0]["coin_flip"])

    def test_model_failure_and_market_outage_do_not_cancel_the_coin(self):
        market = MagicMock()
        market.base_url = "https://data-api.binance.vision"
        market.check_clock.return_value = START - 180000
        engine = Engine(self.store, self.directory.name, market)
        with patch("liveprediction.store.now_ms", return_value=START - 180000), \
             patch("liveprediction.service.now_ms", return_value=START - 180000), \
             patch("liveprediction.store.toss_coin", return_value="up"), \
             patch("liveprediction.service.run_codex", side_effect=RuntimeError("Model unavailable")):
            run_id = engine.predict(START)
        self.assertEqual(self.store.all_rows()[0]["status"], "failed")
        self.assertEqual(self.store.coin_rows()[0]["status"], "ready")
        late = START + HORIZON_MS + 2000
        with patch("liveprediction.store.now_ms", return_value=late), \
             patch("liveprediction.service.now_ms", return_value=late):
            market.price_at.side_effect = OSError("offline")
            engine.settle_due()
            self.assertEqual(self.store.coin_rows()[0]["status"], "pending")
            self.assertIn("offline", self.store.coin_rows()[0]["error"])
            market.price_at.side_effect = lambda stamp, symbol: quote(stamp, "100" if stamp == START else "101")
            engine.settle_due()
        model = self.store.all_rows()[0]
        coin = self.store.coin_rows()[0]
        self.assertEqual((model["status"], model["correct"]), ("failed", None))
        self.assertEqual((coin["status"], coin["correct"], coin["error"]), ("settled", 1, None))
        metrics = self.store.report()["coin_flip"]
        self.assertEqual((metrics["scored"], metrics["correct"], metrics["paired_scored"]), (1, 1, 0))
        with self.assertRaises(sqlite3.IntegrityError), self.store.connect() as db:
            db.execute("UPDATE coin_flips SET correct=0 WHERE id=?", (run_id,))

    def test_paired_statistics_exclude_pre_baseline_history_failures_and_ties(self):
        h = HORIZON_MS
        self.create("legacy", start=START-h, baseline=False)
        self.create("up", direction="up")
        self.create("down", start=START+h, direction="down")
        self.create("flat", start=START+2*h, direction="down")
        self.create("doge-failed", symbol="DOGEUSDT", direction="up", failed=True)
        prices = {("BTCUSDT", START-h): "99", ("BTCUSDT", START): "100",
                  ("BTCUSDT", START+h): "101", ("BTCUSDT", START+2*h): "99",
                  ("BTCUSDT", START+3*h): "99", ("DOGEUSDT", START): "100",
                  ("DOGEUSDT", START+h): "99"}
        requests = []
        market = MagicMock()
        market.base_url = "https://data-api.binance.vision"

        def price_at(stamp, symbol):
            requests.append((symbol, stamp))
            return quote(stamp, prices[(symbol, stamp)])

        market.price_at.side_effect = price_at
        engine = Engine(self.store, self.directory.name, market)
        late = START + 3*h + 2000
        with patch("liveprediction.store.now_ms", return_value=late), \
             patch("liveprediction.service.now_ms", return_value=late):
            engine.settle_due()
            engine.settle_due()
        self.assertEqual(set(requests), set(prices))
        self.assertEqual(len(requests), len(prices), "Share exact reference candles across both methods")
        models = {r["id"]: r for r in self.store.all_rows()}
        for coin in self.store.coin_rows():
            if coin["id"] != "doge-failed":
                for field in ("start_price", "end_price", "start_candle_json", "end_candle_json", "actual_direction"):
                    self.assertEqual(coin[field], models[coin["id"]][field])
        stats = self.store.report()
        btc = stats["by_symbol"]["BTCUSDT"]
        self.assertAlmostEqual(btc["accuracy"], 2/3)
        baseline = btc["coin_flip"]
        self.assertEqual((baseline["total"], baseline["scored"], baseline["correct"], baseline["ties"]), (3, 2, 2, 1))
        self.assertEqual(baseline["paired_scored"], 2)
        self.assertEqual(baseline["paired_coin_accuracy"], 1)
        self.assertEqual(baseline["paired_codex_accuracy"], 0.5)
        self.assertEqual(baseline["first_window_ms"], START)
        doge = stats["by_symbol"]["DOGEUSDT"]["coin_flip"]
        self.assertEqual((doge["scored"], doge["accuracy"], doge["paired_scored"]), (1, 0, 0))
        self.assertEqual(stats["by_symbol"]["ETHUSDT"]["coin_flip"]["total"], 0)
        self.assertIsNone(stats["by_symbol"]["ETHUSDT"]["coin_flip"]["accuracy"])
        self.assertEqual((stats["coin_flip"]["scored"], stats["coin_flip"]["correct"]), (3, 2))
        self.assertEqual(stats["coin_flip"]["paired_scored"], 2)

    def test_backfill_draws_once_reuses_candles_and_preserves_live_records(self):
        h = HORIZON_MS
        self.create("historical-up", baseline=False)
        self.create("historical-flat", start=START+h, baseline=False)
        self.create("historical-failed", symbol="ETHUSDT", baseline=False, failed=True)
        self.create("already-live", symbol="DOGEUSDT")
        self.create("ongoing", symbol="SOLUSDT", start=START+2*h, baseline=False)
        self.create("future", start=START+4*h, baseline=False)
        self.store.create("old-ten", None, "https://data-api.binance.vision", "test", "v1")
        with self.store.connect() as db:
            db.execute("UPDATE predictions SET start_ms=?,due_ms=? WHERE id='old-ten'", (START-600000, START))
        market = MagicMock()
        market.base_url = "https://data-api.binance.vision"
        market.price_at.side_effect = lambda stamp, symbol: quote(stamp, "101" if stamp > START else "100")
        engine = Engine(self.store, self.directory.name, market)
        late = START+2*h+2000
        with patch("liveprediction.store.now_ms", return_value=late), \
             patch("liveprediction.service.now_ms", return_value=late), \
             patch("liveprediction.service.run_codex") as model_call:
            engine.settle_due()
            models_before = self.store.all_rows()
            live_before = self.store.coin_rows()
            market.price_at.reset_mock()
            with patch("liveprediction.baseline.secrets.randbits", side_effect=[1, 0, 1]) as random_bit:
                self.assertEqual(len(engine.backfill_coins()), 3)
                self.assertEqual(engine.backfill_coins(), [])
                self.assertEqual(random_bit.call_count, 3)
            model_call.assert_not_called()
            self.assertEqual(self.store.all_rows(), models_before)
            self.assertEqual([r for r in self.store.coin_rows() if r["origin"] == "live"], live_before)
            self.assertEqual([call.args for call in market.price_at.call_args_list],
                             [(START, "ETHUSDT"), (START+h, "ETHUSDT")])
        backfilled = [r for r in self.store.coin_rows() if r["origin"] == "backfill"]
        self.assertEqual({r["id"] for r in backfilled}, {"historical-up", "historical-flat", "historical-failed"})
        self.assertTrue(all(r["created_ms"] == r["issued_ms"] == late for r in backfilled))
        self.assertTrue(all(r["status"] == "settled" for r in backfilled))
        stats = self.store.report()["coin_flip"]
        self.assertEqual((stats["backfilled_total"], stats["live_total"], stats["total"]), (3, 1, 4))
        self.assertEqual((stats["scored"], stats["correct"], stats["ties"], stats["paired_scored"]), (3, 2, 1, 2))
        for row in public_snapshot(self.store)["predictions"]:
            if row["id"] == "historical-up":
                self.assertEqual(row["coin_flip"]["origin"], "backfill")
                self.assertEqual(row["coin_flip"]["direction"], "up")

    def test_existing_coin_schema_migrates_as_live_without_changing_draws(self):
        self.create("existing")
        before = self.store.coin_rows()[0]
        with self.store.connect() as db:
            db.execute("DROP TRIGGER immutable_coin_origin")
            db.execute("ALTER TABLE coin_flips DROP COLUMN origin")
            db.execute("PRAGMA user_version=3")
        migrated = Store(self.path)
        self.assertEqual(migrated.coin_rows()[0], before)
        with self.assertRaises(sqlite3.IntegrityError), migrated.connect() as db:
            db.execute("UPDATE coin_flips SET origin='backfill' WHERE id='existing'")


if __name__ == "__main__":
    unittest.main()
